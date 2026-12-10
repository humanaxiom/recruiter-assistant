"""Integration (real Postgres) — S3, "Re-parse all", lazy reset.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row). The route
``POST /jobs/{job_id}/resumes/reparse-all`` only STAMPS ``reparse_requested_at``
on eligible rows (``parsed``/``failed``, not withdrawn, not already queued) and
enqueues ``parse_resume(id, True)``. Status, the old parse and the projection
stay put until the worker runs; the worker then does the S1 reset (+ audit +
``resume.unprojected``) on job_try 1 and a normal parse.

Pinned interface: ``resume_service.stamp_reparse_all`` (see
``tests/unit/test_route_resume_reparse_all.py``); audit action
``reparse_all_resumes`` (subject_type ``job``, subject_id = job id, details =
the four counts only, no PII); worker actor ``service`` / ``worker``.

Precedence pinned here: a withdrawn row counts as ``skipped_withdrawn`` whatever
its status. "Already queued" applies to PARSED rows only
(``reparse_requested_at > COALESCE(parsed_at, '-infinity')``); a failed row is
always eligible, so a failed row stamped by an earlier run is not stuck.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest
from arq import Retry
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from testcontainers.postgres import PostgresContainer

from src.api.deps import Role, get_arq, resolve_role
from src.api.routes import resumes as resumes_routes
from src.errors import AppError
from src.models.ddl import init_schema
from src.models.pool import get_db
from src.pipeline.llm import LLMUnavailableError
from src.pipeline.parsing import MIME_TXT
from src.schemas import (
    CandidateInfo,
    CoverLetterParsed,
    ResumeCore,
    ResumeSkillDetail,
    ResumeSkillDetails,
)
from src.services import outbox_service, resume_service, shortlist_service
from src.storage.blob_store import BlobStore
from src.worker import reconcile
from src.worker.resume_tasks import parse_resume

PII_KEY = "b3VyLTMyLWJ5dGUtcGlpLWtleS1mb3ItdGVzdHM="
RESUME_TEXT = """Summary
Experienced backend engineer with a distributed systems background.

Experience
Senior Software Engineer at Acme Corp
2019 - Present
Built distributed systems in Python and Kubernetes.

Education
BSc Computer Science, Example University, 2015

Skills
Python, Kubernetes, PostgreSQL, Redis
"""
NEW_SUMMARY = "Regenerated summary from the new parse."
OLD_PARSED = '{"degraded": false, "summary": "OLD parse content"}'
_T0 = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)

CORE_RESULT = ResumeCore(
    candidate=CandidateInfo(
        name="Regen Candidate",
        email="regen@example.org",
        phone="555-0100",
        location="Waterloo, ON",
    ),
    summary=NEW_SUMMARY,
    total_years_experience=6,
)
SKILLS_RESULT = ResumeSkillDetails(skills=[ResumeSkillDetail(name="Python", years=6)])


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine") as pg:
        yield re.sub(r"\+\w+", "", pg.get_connection_url(), count=1)


@pytest.fixture
async def pg_pool(pg_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=2, max_size=8)
    await init_schema(pool)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE jobs, resumes, outbox, audit_log CASCADE")
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
def blob_store(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


async def _insert_job(pool: asyncpg.Pool) -> uuid.UUID:
    async with pool.acquire() as conn:
        job_id: uuid.UUID = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ($1, $2) RETURNING id",
            "Senior Backend Engineer",
            "Build the ranking pipeline end to end.",
        )
    return job_id


async def _insert_resume(
    pool: asyncpg.Pool,
    job_id: uuid.UUID,
    *,
    status: str = "parsed",
    blob_key: str | None = None,
    parsed_at: dt.datetime | None = None,
    reparse_requested_at: dt.datetime | None = None,
    withdrawn_at: dt.datetime | None = None,
    uploaded_at: dt.datetime | None = None,
) -> uuid.UUID:
    key = blob_key or f"resumes/{uuid.uuid4().hex}.txt"
    data = RESUME_TEXT.encode("utf-8")
    parsed = OLD_PARSED if status == "parsed" else None
    if status == "parsed" and parsed_at is None:
        parsed_at = _T0
    async with pool.acquire() as conn:
        resume_id: uuid.UUID = await conn.fetchval(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status,
                parsed, parsed_at, failure_reason, reparse_requested_at,
                withdrawn_at, uploaded_at
            ) VALUES (
                $1, $2, 'ada-lovelace.txt', $3, $4, $5, TRUE, $6,
                $7::jsonb, $8, $9, $10, $11, COALESCE($12, now())
            )
            RETURNING id
            """,
            job_id,
            key,
            MIME_TXT,
            len(data),
            uuid.uuid4().hex + hashlib.sha256(key.encode()).hexdigest()[:32],
            status,
            parsed,
            parsed_at,
            "boom" if status == "failed" else None,
            reparse_requested_at,
            withdrawn_at,
            uploaded_at,
        )
    return resume_id


async def _row(pool: asyncpg.Pool, resume_id: uuid.UUID) -> asyncpg.Record:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM resumes WHERE id = $1", resume_id)
    assert row is not None
    return row


async def _outbox(pool: asyncpg.Pool, *ids: uuid.UUID) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return list(
            await conn.fetch(
                "SELECT aggregate_id, event_type FROM outbox "
                "WHERE aggregate_id = ANY($1::uuid[]) ORDER BY id",
                list(ids),
            )
        )


async def _audit(pool: asyncpg.Pool, action: str) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return list(
            await conn.fetch(
                "SELECT * FROM audit_log WHERE action = $1 ORDER BY id", action
            )
        )


def _build_app(pool: asyncpg.Pool, arq: MagicMock) -> FastAPI:
    app = FastAPI()
    app.include_router(resumes_routes.router)

    async def _get_db_override() -> AsyncIterator[Any]:
        async with pool.acquire() as conn:
            yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[get_arq] = lambda: arq
    app.dependency_overrides[resolve_role] = lambda: Role.ADMIN

    @app.exception_handler(AppError)
    async def _h(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app


async def _reparse_all(
    pool: asyncpg.Pool, job_id: uuid.UUID, arq: MagicMock | None = None
) -> tuple[Any, MagicMock]:
    arq = arq or MagicMock(enqueue_job=AsyncMock())
    app = _build_app(pool, arq)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/jobs/{job_id}/resumes/reparse-all")
    return resp, arq


class _Seed(SimpleNamespace):
    job_id: uuid.UUID
    parsed_a: uuid.UUID
    parsed_b: uuid.UUID
    failed: uuid.UUID
    uploaded: uuid.UUID
    parsing: uuid.UUID
    withdrawn_parsed: uuid.UUID
    withdrawn_uploaded: uuid.UUID
    already_queued: uuid.UUID


async def _seed_mix(pool: asyncpg.Pool) -> _Seed:
    job_id = await _insert_job(pool)
    return _Seed(
        job_id=job_id,
        parsed_a=await _insert_resume(pool, job_id),
        # a stale, OLDER reparse stamp does not count as queued
        parsed_b=await _insert_resume(
            pool, job_id, reparse_requested_at=_T0 - dt.timedelta(hours=2)
        ),
        # a failed row stamped by an earlier run is still eligible
        failed=await _insert_resume(
            pool, job_id, status="failed", reparse_requested_at=_T0
        ),
        uploaded=await _insert_resume(pool, job_id, status="uploaded"),
        parsing=await _insert_resume(pool, job_id, status="parsing"),
        withdrawn_parsed=await _insert_resume(pool, job_id, withdrawn_at=_T0),
        withdrawn_uploaded=await _insert_resume(
            pool, job_id, status="uploaded", withdrawn_at=_T0
        ),
        already_queued=await _insert_resume(
            pool, job_id, reparse_requested_at=_T0 + dt.timedelta(hours=1)
        ),
    )


# ── the route: lazy stamp, counts, enqueue ────────────────────────────────


@pytest.mark.asyncio
async def test_route_counts_each_skip_category_over_a_mixed_job(
    pg_pool: asyncpg.Pool,
) -> None:
    s = await _seed_mix(pg_pool)
    resp, _ = await _reparse_all(pg_pool, s.job_id)
    assert resp.status_code == 202
    assert resp.json() == {
        "queued": 3,
        "skipped_in_flight": 2,
        "skipped_withdrawn": 2,
        "skipped_already_queued": 1,
    }


@pytest.mark.asyncio
async def test_route_enqueues_exactly_the_eligible_rows_with_regenerate_true(
    pg_pool: asyncpg.Pool,
) -> None:
    s = await _seed_mix(pg_pool)
    _, arq = await _reparse_all(pg_pool, s.job_id)
    calls = arq.enqueue_job.await_args_list
    assert {c.args for c in calls} == {
        ("parse_resume", str(i), True) for i in (s.parsed_a, s.parsed_b, s.failed)
    }
    assert len(calls) == 3
    assert all(c.kwargs == {} for c in calls)


@pytest.mark.asyncio
async def test_route_is_lazy_rows_keep_status_parse_and_get_no_outbox_row(
    pg_pool: asyncpg.Pool,
) -> None:
    s = await _seed_mix(pg_pool)
    before = {i: await _row(pg_pool, i) for i in (s.parsed_a, s.parsed_b, s.failed)}
    resp, _ = await _reparse_all(pg_pool, s.job_id)
    assert resp.status_code == 202
    for rid, old in before.items():
        row = await _row(pg_pool, rid)
        assert row["status"] == old["status"]
        assert row["parsed"] == old["parsed"]
        assert row["parsed_at"] == old["parsed_at"]
        assert row["failure_reason"] == old["failure_reason"]
        assert row["reconcile_attempts"] == old["reconcile_attempts"]
        assert row["reparse_requested_at"] is not None
        assert (
            old["reparse_requested_at"] is None
            or row["reparse_requested_at"] > old["reparse_requested_at"]
        )
    assert (await _row(pg_pool, s.parsed_a))["status"] == "parsed"
    assert (await _row(pg_pool, s.failed))["status"] == "failed"
    assert await _outbox(pg_pool, *before) == []


@pytest.mark.asyncio
async def test_route_stamps_only_eligible_rows_and_only_this_job(
    pg_pool: asyncpg.Pool,
) -> None:
    s = await _seed_mix(pg_pool)
    other_job = await _insert_job(pg_pool)
    other = await _insert_resume(pg_pool, other_job)
    untouched = (s.uploaded, s.parsing, s.withdrawn_parsed, s.withdrawn_uploaded, other)
    before = {i: (await _row(pg_pool, i))["reparse_requested_at"] for i in untouched}
    q_before = (await _row(pg_pool, s.already_queued))["reparse_requested_at"]
    resp, _ = await _reparse_all(pg_pool, s.job_id)
    assert resp.status_code == 202
    for rid, stamp in before.items():
        assert (await _row(pg_pool, rid))["reparse_requested_at"] == stamp
    assert (await _row(pg_pool, s.already_queued))["reparse_requested_at"] == q_before


@pytest.mark.asyncio
async def test_a_second_click_queues_no_parsed_row_twice(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    for _ in range(3):
        await _insert_resume(pg_pool, job_id)
    first, _ = await _reparse_all(pg_pool, job_id)
    second, arq2 = await _reparse_all(pg_pool, job_id)
    assert first.json()["queued"] == 3
    assert second.status_code == 202
    assert second.json() == {
        "queued": 0,
        "skipped_in_flight": 0,
        "skipped_withdrawn": 0,
        "skipped_already_queued": 3,
    }
    arq2.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_404s_for_an_unknown_job_and_writes_nothing(
    pg_pool: asyncpg.Pool,
) -> None:
    resp, arq = await _reparse_all(pg_pool, uuid.uuid4())
    assert resp.status_code == 404
    # the service's own NotFoundError, not FastAPI's "no such route" 404
    assert resp.json()["code"] == "resource.not_found"
    arq.enqueue_job.assert_not_awaited()
    assert await _audit(pg_pool, "reparse_all_resumes") == []


@pytest.mark.asyncio
async def test_route_on_an_empty_job_is_202_with_zero_counts(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resp, arq = await _reparse_all(pg_pool, job_id)
    assert resp.status_code == 202
    assert resp.json() == {
        "queued": 0,
        "skipped_in_flight": 0,
        "skipped_withdrawn": 0,
        "skipped_already_queued": 0,
    }
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_writes_one_batch_audit_row_with_counts_only(
    pg_pool: asyncpg.Pool,
) -> None:
    s = await _seed_mix(pg_pool)
    await _reparse_all(pg_pool, s.job_id)
    rows = await _audit(pg_pool, "reparse_all_resumes")
    assert len(rows) == 1
    row = rows[0]
    assert row["subject_type"] == "job"
    assert row["subject_id"] == s.job_id
    details = row["details"]
    details = json.loads(details) if isinstance(details, str) else details
    assert details == {
        "queued": 3,
        "skipped_in_flight": 2,
        "skipped_withdrawn": 2,
        "skipped_already_queued": 1,
    }
    assert "ada-lovelace" not in json.dumps(dict(row), default=str)
    # the batch is one row: no per-résumé reparse_resume audit at route time
    assert await _audit(pg_pool, "reparse_resume") == []


# ── S2 marker end to end ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_out_of_date_marker_counts_a_row_the_moment_it_is_stamped(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    kept = await _insert_resume(pg_pool, job_id)
    await _insert_resume(pg_pool, job_id)
    await _insert_resume(pg_pool, job_id, withdrawn_at=_T0)
    async with pg_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO shortlist_entries (
                job_id, resume_id, rank, score_final, score_breakdown,
                evidence, pipeline_meta, generated_at
            ) VALUES ($1, $2, 1, 0.5, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, $3)
            """,
            job_id,
            kept,
            _T0,
        )
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 0
    resp, _ = await _reparse_all(pg_pool, job_id)
    assert resp.json()["queued"] == 2
    async with pg_pool.acquire() as conn:
        # REVIEW FIX D (deliberate spec change): a stamped row is only QUEUED,
        # its old parse is still the current one, so it is not "re-parsed since
        # the ranking" yet. It counts once its re-parse has finished.
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 0
        await conn.execute(
            "UPDATE resumes SET parsed_at = now() "
            "WHERE job_id = $1 AND reparse_requested_at IS NOT NULL",
            job_id,
        )
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 2


# ── the reconciler ignores a queued parsed row ────────────────────────────


@pytest.mark.asyncio
async def test_the_reconciler_never_selects_a_queued_parsed_row(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    rid = await _insert_resume(pg_pool, job_id, uploaded_at=old, parsed_at=old)
    await _reparse_all(pg_pool, job_id)
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE resumes SET reparse_requested_at = $2 WHERE id = $1",
            rid,
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
        )
    arq = MagicMock(enqueue_job=AsyncMock())
    result = await reconcile.reconcile_stalled_parses({"pg_pool": pg_pool, "arq": arq})
    arq.enqueue_job.assert_not_awaited()
    assert "requeued=0" in result
    row = await _row(pg_pool, rid)
    assert row["status"] == "parsed"
    assert row["reconcile_attempts"] in (0, None)


# ── the worker: lazy reset on try 1, then a normal parse ──────────────────


def _make_llm(*, fail_first: bool = False) -> MagicMock:
    state = {"calls": 0}

    async def _chat_json(messages: Any, schema: Any, **kwargs: Any) -> Any:
        state["calls"] += 1
        if fail_first and state["calls"] == 1:
            raise LLMUnavailableError("circuit breaker open")
        if schema is ResumeCore:
            return CORE_RESULT
        if schema is ResumeSkillDetails:
            return SKILLS_RESULT
        if schema is CoverLetterParsed:
            return CoverLetterParsed()
        raise AssertionError(f"unexpected schema: {schema!r}")

    return MagicMock(chat_json=AsyncMock(side_effect=_chat_json))


def _make_embedder() -> MagicMock:
    async def _embed(texts: Any) -> list[list[float]]:
        return [[float(i) + 0.1] * 8 for i in range(len(texts))]

    return MagicMock(embed=AsyncMock(side_effect=_embed))


async def _stamped_resume(
    pool: asyncpg.Pool, blob_store: BlobStore, *, status: str = "parsed", **kw: Any
) -> uuid.UUID:
    key = f"resumes/{uuid.uuid4().hex}.txt"
    await blob_store.put(key, RESUME_TEXT.encode("utf-8"))
    job_id = await _insert_job(pool)
    rid = await _insert_resume(
        pool,
        job_id,
        status=status,
        blob_key=key,
        reparse_requested_at=dt.datetime.now(dt.UTC),
        **kw,
    )
    return rid


async def _run(
    pool: asyncpg.Pool,
    blob_store: BlobStore,
    rid: uuid.UUID,
    *,
    llm: MagicMock | None = None,
    job_try: int = 1,
    regenerate: bool = True,
) -> str:
    ctx: dict[str, Any] = {
        "pg_pool": pool,
        "llm": llm or _make_llm(),
        "embedder": _make_embedder(),
        "blob_store": blob_store,
        "job_try": job_try,
    }
    with patch(
        "src.services.pii.get_settings", return_value=SimpleNamespace(pii_key=PII_KEY)
    ):
        result: str = await parse_resume(ctx, str(rid), regenerate)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["parsed", "failed"])
async def test_worker_regenerates_a_stamped_row_to_parsed_with_new_data(
    pg_pool: asyncpg.Pool, blob_store: BlobStore, start: str
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store, status=start)
    assert await _run(pg_pool, blob_store, rid) == "parsed"
    row = await _row(pg_pool, rid)
    assert row["status"] == "parsed"
    parsed = row["parsed"]
    parsed = json.loads(parsed) if isinstance(parsed, str) else parsed
    assert parsed["summary"] == NEW_SUMMARY
    assert row["failure_reason"] is None
    assert row["parsed_at"] is not None
    assert row["parsed_at"] > _T0
    events = [r["event_type"] for r in await _outbox(pg_pool, rid)]
    assert events == ["resume.unprojected", "resume.parsed"]


@pytest.mark.asyncio
async def test_worker_reset_audits_one_reparse_resume_as_the_worker_service(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store)
    await _run(pg_pool, blob_store, rid)
    rows = await _audit(pg_pool, "reparse_resume")
    assert len(rows) == 1
    assert rows[0]["subject_id"] == rid
    assert rows[0]["actor_kind"] == "service"
    assert rows[0]["actor_service"] == "worker"


@pytest.mark.asyncio
async def test_llm_unavailable_on_try_one_then_try_two_does_not_strand_the_row(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store)
    llm = _make_llm(fail_first=True)
    with pytest.raises(Retry):
        await _run(pg_pool, blob_store, rid, llm=llm, job_try=1)
    mid = await _row(pg_pool, rid)
    assert mid["status"] == "parsing"
    assert mid["parsed"] is None

    assert await _run(pg_pool, blob_store, rid, llm=llm, job_try=2) == "parsed"
    row = await _row(pg_pool, rid)
    assert row["status"] == "parsed"
    # the reset ran exactly once, on try 1: one unprojected event, one audit row
    events = [r["event_type"] for r in await _outbox(pg_pool, rid)]
    assert events == ["resume.unprojected", "resume.parsed"]
    assert len(await _audit(pg_pool, "reparse_resume")) == 1


@pytest.mark.asyncio
async def test_worker_skips_a_row_withdrawn_after_the_route_stamped_it(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store)
    async with pg_pool.acquire() as conn:
        await conn.execute("UPDATE resumes SET withdrawn_at = now() WHERE id = $1", rid)
    llm = _make_llm()
    assert await _run(pg_pool, blob_store, rid, llm=llm) == "stale"
    llm.chat_json.assert_not_awaited()
    row = await _row(pg_pool, rid)
    assert row["status"] == "parsed"
    assert json.loads(row["parsed"])["summary"] == "OLD parse content"
    assert await _outbox(pg_pool, rid) == []
    assert await _audit(pg_pool, "reparse_resume") == []


@pytest.mark.asyncio
async def test_worker_skips_a_row_already_in_flight_without_exception(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store, status="parsing")
    llm = _make_llm()
    assert await _run(pg_pool, blob_store, rid, llm=llm, job_try=1) == "stale"
    llm.chat_json.assert_not_awaited()
    assert (await _row(pg_pool, rid))["status"] == "parsing"
    assert await _outbox(pg_pool, rid) == []


# ── review fix C: a refused regenerate must not leave "re-parse queued" ────


async def _list_item(pool: asyncpg.Pool, job_id: uuid.UUID, rid: uuid.UUID) -> Any:
    with patch(
        "src.services.pii.get_settings", return_value=SimpleNamespace(pii_key=PII_KEY)
    ):
        async with pool.acquire() as conn:
            items = await resume_service.list_for_job(conn, job_id=job_id)
    (item,) = [i for i in items if i.id == rid]
    return item


async def _seed_delivered_payload(pool: asyncpg.Pool, rid: uuid.UUID) -> None:
    """A delivered ``resume.parsed`` so a reinstate replays it (the row was
    projected before it was withdrawn), keeping this test about the stamp."""
    async with pool.acquire() as conn:
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=rid,
            event_type="resume.parsed",
            payload={"marker": "projected"},
        )
        await conn.execute("UPDATE outbox SET delivered_at = now()")


@pytest.mark.asyncio
async def test_a_withdrawn_after_stamp_row_is_not_reported_queued_and_can_be_requeued(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store)
    job_id = (await _row(pg_pool, rid))["job_id"]
    await _seed_delivered_payload(pg_pool, rid)
    async with pg_pool.acquire() as conn:
        await conn.execute("UPDATE resumes SET withdrawn_at = now() WHERE id = $1", rid)

    # a withdrawn row is never "re-parse queued" (nothing will run for it)
    assert (await _list_item(pg_pool, job_id, rid)).reparse_queued is False

    # the worker refuses the regenerate; the stamp must not outlive the refusal
    assert await _run(pg_pool, blob_store, rid) == "stale"
    row = await _row(pg_pool, rid)
    assert row["status"] == "parsed"
    assert row["reparse_requested_at"] <= row["parsed_at"]

    async with pg_pool.acquire() as conn:
        await resume_service.reinstate_resume(
            conn,
            rid,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test",
        )
    assert (await _row(pg_pool, rid))["status"] == "parsed"
    assert (await _list_item(pg_pool, job_id, rid)).reparse_queued is False

    resp, arq = await _reparse_all(pg_pool, job_id)
    assert resp.json()["queued"] == 1
    assert resp.json()["skipped_already_queued"] == 0
    arq.enqueue_job.assert_awaited_once_with("parse_resume", str(rid), True)


@pytest.mark.asyncio
async def test_a_stamped_withdrawn_row_is_not_reported_queued_even_before_the_worker(
    pg_pool: asyncpg.Pool, blob_store: BlobStore
) -> None:
    rid = await _stamped_resume(pg_pool, blob_store, withdrawn_at=_T0)
    job_id = (await _row(pg_pool, rid))["job_id"]
    assert (await _list_item(pg_pool, job_id, rid)).reparse_queued is False
