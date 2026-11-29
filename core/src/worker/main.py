"""arq worker — async task queue backed by Redis.

On startup the worker opens its own asyncpg pool, applies the idempotent
Postgres DDL, bootstraps the Neo4j constraints + vector indexes, and builds the
per-process singletons the parse tasks resolve off ``ctx``:

===================  =========================================================
``ctx`` key          value
===================  =========================================================
``pg_pool``          ``asyncpg.Pool``  (NOT ``pool`` — hris's key; do not drift)
``neo4j``            ``neo4j.AsyncDriver``
``blob_store``       ``src.storage.blob_store.BlobStore`` (no MinIO anywhere)
``llm``              ``src.pipeline.llm.LLMClient`` (local Ollama, /v1)
``redis``            ``redis.asyncio.Redis`` — backs the embedding cache
``arq``              ``arq.ArqRedis`` — enqueue OTHER jobs (the reconcile cron)
``embedder``         ``src.pipeline.llm.CachedEmbedder``
===================  =========================================================

Phase 3 registers the two parse tasks (``WorkerSettings.functions``); Phase 4d
appends the ranking write-path tasks (``shortlist_job`` / ``reverse_match_job``)
to the same registry. Phase 4b adds the graph-projection drainer
(``src.worker.graph_tasks.project_to_graph``) as a ``WorkerSettings.cron_jobs``
entry rather than a ``functions`` entry: it is never enqueued by name (nothing
calls ``arq.enqueue_job("project_to_graph")`` — it runs strictly on its own
schedule), and arq dispatches cron jobs independently of the ``functions``
registry. Keeping it out of ``functions`` means the registry stays exactly the
four enqueue-by-id tasks (see ``test_worker_wiring.py``).
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg
import redis.asyncio as aioredis
from arq import cron
from arq.connections import RedisSettings, create_pool
from neo4j import AsyncGraphDatabase
from sfu_telemetry.arq_ext import instrument_arq_pool, job_hooks

from src.models.ddl import init_schema
from src.pipeline.llm import CachedEmbedder, LLMClient
from src.pipeline.llm.client import read_api_key_file
from src.settings import get_settings
from src.storage.blob_store import BlobStore
from src.telemetry import setup_telemetry
from src.worker.export_tasks import build_resume_export, expire_resume_exports
from src.worker.graph_tasks import project_to_graph
from src.worker.interview_tasks import generate_interview_questions
from src.worker.manager_prompt_task import extract_manager_prompt
from src.worker.matching_tasks import reverse_match_job, shortlist_job
from src.worker.neo4j_bootstrap import bootstrap_neo4j_schema
from src.worker.reconcile import reconcile_stalled_parses
from src.worker.resume_tasks import parse_resume
from src.worker.split_tasks import expire_split_requests, segment_taleo_export
from src.worker.taleo_sync_task import sync_taleo_jobs
from src.worker.tasks import parse_job

logger = logging.getLogger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    s = get_settings()
    # Fail loud on a misconfigured deploy BEFORE opening any pool/driver/store:
    # pii.set_pii_key binds settings.pii_key (default "") into the app.pii_key
    # GUC unconditionally, so an unset PII_KEY would silently pgp_sym_encrypt
    # every resume's PII with an EMPTY passphrase (weak-key ciphertext) instead
    # of refusing to start.
    if not s.pii_key:
        raise RuntimeError(
            "PII_KEY is empty — refusing to start the worker; pgcrypto would "
            "encrypt candidate PII with an empty passphrase. Set PII_KEY."
        )
    # ADR-008: same discipline as PII_KEY above — an empty salt makes every
    # non-vocab Skill node's hash key dictionary-attackable (an attacker who
    # can read the graph can precompute hashes of common names/phrases and
    # confirm one is present). Fail loud before any pool/driver/store opens.
    if not s.skill_hash_salt:
        raise RuntimeError(
            "SKILL_HASH_SALT is empty — refusing to start the worker; "
            "non-vocab Skill nodes would be keyed by an unsalted (dictionary-"
            "attackable) hash. Set SKILL_HASH_SALT."
        )
    pool = await asyncpg.create_pool(
        dsn=s.postgres_dsn,
        min_size=s.postgres_pool_min,
        max_size=s.postgres_pool_max,
        command_timeout=30,
    )
    await init_schema(pool)
    ctx["pg_pool"] = pool

    driver = AsyncGraphDatabase.driver(
        s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_password)
    )
    await bootstrap_neo4j_schema(driver)
    ctx["neo4j"] = driver

    # The worker builds its own store (not shared with the API); the parse tasks
    # read it off the ctx.
    ctx["blob_store"] = BlobStore(s.storage_dir)

    # Every knob comes from settings — the client is the ONLY egress, and it
    # points at the local Ollama /v1 endpoint. No cloud inference, ever.
    # Resolved first so a bad LLM_API_KEY_FILE fails startup, not the first call.
    api_key = read_api_key_file(s.llm_api_key_file)
    llm = LLMClient(
        s.llm_base_url,
        s.llm_model_generation,
        s.llm_model_embedding,
        timeout_s=s.llm_timeout_s,
        max_retries=s.llm_max_retries,
        breaker_threshold=s.llm_breaker_threshold,
        breaker_cooldown_s=s.llm_breaker_cooldown_s,
        debug_llm=s.debug_llm,
        native_chat=s.llm_ollama_native,
        api_key=api_key,
        # The 768-d contract, enforced at the source: the same settings value
        # bootstrap_neo4j_schema builds the vector indexes from. A model that
        # returns a different width now fails at embed() instead of surfacing
        # as an opaque Neo4j write error in Phase 4.
        expected_dim=s.llm_embedding_dim,
    )
    ctx["llm"] = llm

    # ⚠️ This OVERWRITES arq's own ``ctx["redis"]``, which is an ``ArqRedis``
    # (the thing with ``enqueue_job``), replacing it with a plain client used
    # for the embedding cache. Anything that later expects arq's documented
    # ctx["redis"] gets an object without ``enqueue_job`` — which is exactly how
    # `reconcile_stalled_parses` shipped inert, then crashed on
    # ``'Redis' object has no attribute 'enqueue_job'`` once its silent guard
    # was made loud. Left in place (the cache genuinely wants a plain client)
    # but the queue now gets its OWN key below rather than fighting over this
    # one.
    #
    # Same Redis instance as the arq broker, different key space (``emb:v1:*``).
    redis_client: aioredis.Redis[bytes] = aioredis.from_url(s.redis_url)
    ctx["redis"] = redis_client

    # The queue client tasks use to enqueue OTHER jobs (the reconcile cron).
    # Distinct key, so it cannot be clobbered by the cache client above and a
    # reader cannot get the wrong type depending on startup ordering.
    # Instrumented (ADR-048) so a job enqueued from inside another job — the
    # reconcile cron re-queueing a stalled parse — carries its trace onward.
    ctx["arq"] = instrument_arq_pool(
        await create_pool(RedisSettings.from_dsn(s.redis_url))
    )
    ctx["embedder"] = CachedEmbedder(
        llm,
        redis_client,
        s.llm_model_embedding,
        ttl_s=s.embedding_cache_ttl_s,
    )

    logger.info("worker.startup.ok")


async def startup_with_telemetry(ctx: dict[str, Any]) -> None:
    """Production ``on_startup``: configure telemetry, then :func:`startup`.

    Separate from ``startup`` (ADR-048) so the wiring tests that call
    ``startup`` directly never reconfigure process-wide logging. arq configures
    its own ``arq`` logger before this runs; ``setup_telemetry`` routes it
    through the JSON handler.
    """
    setup_telemetry("worker")
    await startup(ctx)


# ADR-048: rejoin the enqueuing request's trace for every job. The carrier is
# read from ``ctx["arq"]`` (the plain ``ctx["redis"]`` is the embedding cache's
# client — see the warning above). ``project_to_graph`` runs every 5s on its
# own schedule; giving each tick a root trace would drown the useful ones.
_on_job_start, _on_job_end = job_hooks(
    redis_ctx_key="arq", skip_root=("project_to_graph",)
)


async def shutdown(ctx: dict[str, Any]) -> None:
    llm = ctx.get("llm")
    if llm is not None:
        await llm.aclose()
    redis_client = ctx.get("redis")
    if redis_client is not None:
        await redis_client.aclose()
    arq_pool = ctx.get("arq")
    if arq_pool is not None:
        await arq_pool.aclose()
    driver = ctx.get("neo4j")
    if driver is not None:
        await driver.close()
    pool = ctx.get("pg_pool")
    if pool is not None:
        await pool.close()


class WorkerSettings:
    # Phase 3: parse tasks, enqueued by id (parse_job(ctx, job_id_str) etc).
    # Phase 4d ADDS the ranking write-path tasks (shortlist_job /
    # reverse_match_job) to the SAME registry — the outbox drainer
    # (project_to_graph) stays a cron_jobs entry, never enqueued by name.
    #
    # ADR-046 adds ``sync_taleo_jobs``, which IS enqueued by name (the admin
    # trigger route posts it), so it belongs in ``functions`` as well as having
    # a cron entry below. It is the only task here that can egress, and it
    # short-circuits on ``TALEO_ENABLED=false`` before constructing a client.
    functions: list[Any] = [
        parse_job,
        parse_resume,
        shortlist_job,
        reverse_match_job,
        sync_taleo_jobs,
        # SPONSOR I4, 2026-09-03. Enqueued by name from PATCH /jobs/{id}
        # whenever that request touches the manager note.
        extract_manager_prompt,
        # In-app Taleo split: enqueued by name from the split-upload route.
        segment_taleo_export,
        # Résumé export (as-is + anonymized ZIP) as a background job: enqueued by
        # name from POST /jobs/{id}/resumes/exports.
        build_resume_export,
        # Interview-question generator (S2): enqueued by name from
        # POST /shortlist/{entry_id}/interview-questions, ids only.
        generate_interview_questions,
    ]
    # Phase 4b: the graph-projection drainer runs on its own schedule, not by
    # enqueue — every ~5s, matching decision 3's rationale (skill resolution
    # must be cheap enough to finish well inside one cron tick).
    # `reconcile_stalled_parses` runs once a minute. A résumé row is the source
    # of truth for "this candidate needs parsing", but the WORK ITEM lives only
    # in Redis — lose the queue and the row is stranded non-terminal forever
    # with nothing to retry it. That is not hypothetical: doctor.sh found 20
    # résumés stuck since July. It also matters more here than in most systems,
    # because the GPU peer is shared and its capacity comes and goes, so work
    # must survive the windows where the model is unavailable.
    #
    # A cron entry, not a `functions` entry, for the same reason
    # `project_to_graph` is: nothing enqueues it by name.
    cron_jobs = [
        cron(project_to_graph, second=set(range(0, 60, 5))),
        cron(reconcile_stalled_parses, second={7}),
        # ADR-046 -- daily at 03:00 UTC, after retention work and well away from
        # business hours in Vancouver. Once a day is the whole cadence: these
        # are job postings, and the politeness budget against a university's
        # public careers site matters more than freshness. A deployment with
        # TALEO_ENABLED=false still fires this tick; the task returns
        # "skipped" without opening a socket.
        cron(sync_taleo_jobs, hour={3}, minute={0}),
        # Hourly at :17 -- expire unaccepted split proposals, sweep orphan
        # split_sources/ blobs, re-queue stalled segmentations. Cron-only: never
        # enqueued by name, so it stays out of `functions`.
        cron(expire_split_requests, minute={17}),
        # Hourly at :43 -- expire built export ZIPs past their TTL and sweep orphan
        # resume_exports/ blobs. Cron-only: never enqueued by name.
        cron(expire_resume_exports, minute={43}),
    ]
    on_startup = startup_with_telemetry
    on_shutdown = shutdown
    on_job_start = _on_job_start
    on_job_end = _on_job_end
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    # FU-7 (ADR-021 §3): the arq JOB-layer retry ceiling, sourced from the
    # SAME settings value `parse_resume`'s `LLMUnavailableError` boundary
    # reads via `ctx["job_try"]` — see `src/settings.py::resume_parse_max_tries`.
    # Must stay a plain class attribute (arq's `get_kwargs` reads it directly
    # off `WorkerSettings`), never `arq.func(...)`.
    max_tries = get_settings().resume_parse_max_tries
    max_jobs = 4
    job_timeout = 3600  # local inference is slow; ranking a batch takes a while
