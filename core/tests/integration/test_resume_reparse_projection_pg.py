"""Integration tests — S1 of the résumé regenerate feature (DECISION-LOG
2026-12-07): a reset-for-reparse UNPROJECTS the résumé through the real outbox
drainer, against REAL Postgres + REAL Neo4j (testcontainers).

Why a real graph: the defect this closes is that, before the change, a reset
left the Neo4j ``Resume`` node in place while the Postgres ``parsed`` column
was NULL, so a ranking run mid-re-parse scored a candidate with no data (and
persisted over a good shortlist). Only a real index can show the node is gone,
and later back, or that it STAYS gone after a degraded parse (which enqueues
no ``resume.parsed`` outbox row at all).

None of ``reset_for_reparse``'s actor parameters, the ``resume.unprojected``
event or the drainer branch for it exist yet — every test below fails today.
RED half of the TDD cycle.
"""

from __future__ import annotations

import random
import re
import uuid
import zlib
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from neo4j import AsyncDriver, AsyncGraphDatabase
from testcontainers.neo4j import Neo4jContainer
from testcontainers.postgres import PostgresContainer

from src.models.ddl import init_schema
from src.pipeline.matching.orchestrator import stage1_coarse
from src.services import outbox_service, resume_service
from src.settings import get_settings
from src.worker.graph_tasks import project_to_graph
from src.worker.neo4j_bootstrap import bootstrap_neo4j_schema

_DIM = get_settings().llm_embedding_dim


def _vec(seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.uniform(-1.0, 1.0) for _ in range(_DIM)]


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine") as pg:
        yield re.sub(r"\+\w+", "", pg.get_connection_url(), count=1)


@pytest.fixture(scope="session")
def neo4j_container() -> Iterator[Neo4jContainer]:
    with Neo4jContainer("neo4j:5-community") as container:
        yield container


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
async def neo4j_driver(neo4j_container: Neo4jContainer) -> AsyncIterator[AsyncDriver]:
    driver = AsyncGraphDatabase.driver(
        neo4j_container.get_connection_url(), auth=("neo4j", neo4j_container.password)
    )
    await bootstrap_neo4j_schema(driver)
    async with driver.session() as session:
        await session.run("MATCH (n) DETACH DELETE n")
    try:
        yield driver
    finally:
        await driver.close()


def _ctx(pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver) -> dict[str, Any]:
    async def _embed(texts: Any) -> list[list[float]]:
        return [_vec(zlib.crc32(t.encode())) for t in texts]

    return {
        "pg_pool": pg_pool,
        "neo4j": neo4j_driver,
        "llm": MagicMock(chat_json=AsyncMock(return_value=MagicMock(match=None))),
        "embedder": MagicMock(embed=AsyncMock(side_effect=_embed)),
    }


async def _insert_job(pool: asyncpg.Pool) -> uuid.UUID:
    async with pool.acquire() as conn:
        job_id: uuid.UUID = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ($1, $2) RETURNING id",
            "Senior Backend Engineer",
            "Build and operate REST APIs and data pipelines on PostgreSQL.",
        )
    return job_id


async def _enqueue_job_parsed(pool: asyncpg.Pool, job_id: uuid.UUID) -> None:
    payload = {
        "embedding": _vec(2),
        "extracted": {
            "title": "Senior Backend Engineer",
            "required_skills": [{"name": "python", "min_years": 4}],
            "nice_to_have_skills": [],
            "min_years_experience": 4,
            "education": {"min_level": "bachelors", "fields": []},
            "location": None,
            "remote_policy": None,
            "responsibilities": [],
        },
        "prompt_version": "jd_extract_v1",
    }
    async with pool.acquire() as conn:
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="job",
            aggregate_id=job_id,
            event_type="job.parsed",
            payload=payload,
        )


async def _insert_resume(pool: asyncpg.Pool, job_id: uuid.UUID) -> uuid.UUID:
    async with pool.acquire() as conn:
        resume_id: uuid.UUID = await conn.fetchval(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status
            ) VALUES ($1, $2, 'resume.pdf', 'application/pdf', 1024, $3, TRUE, 'parsed')
            RETURNING id
            """,
            job_id,
            f"resumes/{uuid.uuid4().hex}.pdf",
            uuid.uuid4().hex,
        )
    return resume_id


async def _enqueue_resume_parsed(
    pool: asyncpg.Pool, *, resume_id: uuid.UUID, job_id: uuid.UUID, summary_seed: int
) -> None:
    payload = {
        "parsed": {
            "total_years_experience": 6,
            "skills": [
                {
                    "name": "python",
                    "years": 6,
                    "last_used_year": 2026,
                    "evidence_chunk_ids": ["c_001"],
                },
            ],
            "experience": [],
            "education": [],
            "chunks": [{"id": "c_001", "section": "experience", "page": 1}],
            "cover_letter_chunks": [],
        },
        "summary_emb": _vec(summary_seed),
        "chunk_embs": {"c_001": _vec(summary_seed + 1000)},
        "prompt_version": "resume_core_v1+resume_skills_v2",
        "job_id": str(job_id),
    }
    async with pool.acquire() as conn:
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=resume_id,
            event_type="resume.parsed",
            payload=payload,
        )


async def _reset(pool: asyncpg.Pool, resume_id: uuid.UUID) -> bool:
    async with pool.acquire() as conn:
        return await resume_service.reset_for_reparse(
            conn,
            resume_id,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test-actor",
        )


async def _node_exists(driver: AsyncDriver, resume_id: uuid.UUID) -> bool:
    async with driver.session() as session:
        result = await session.run(
            "MATCH (r:Resume {id: $rid}) RETURN count(r) AS n", rid=str(resume_id)
        )
        record = await result.single()
    assert record is not None
    return bool(record["n"])


async def _project_one(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver, seed: int
) -> tuple[uuid.UUID, uuid.UUID, dict[str, Any]]:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(pg_pool, job_id)
    await _enqueue_job_parsed(pg_pool, job_id)
    await _enqueue_resume_parsed(
        pg_pool, resume_id=resume_id, job_id=job_id, summary_seed=seed
    )
    ctx = _ctx(pg_pool, neo4j_driver)
    assert await project_to_graph(ctx, batch=10) == 2
    assert await _node_exists(neo4j_driver, resume_id)
    return job_id, resume_id, ctx


@pytest.mark.asyncio
async def test_reset_then_drain_unprojects_a_clean_resume(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 101)

    assert await _reset(pg_pool, resume_id) is True
    assert await project_to_graph(ctx, batch=10) == 1, "unprojected row drained"

    assert not await _node_exists(neo4j_driver, resume_id)
    after = await stage1_coarse(neo4j_driver, job_id, k=10)
    assert resume_id not in {c.resume_id for c in after}


@pytest.mark.asyncio
async def test_reset_then_clean_parse_then_drain_projects_it_back(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 202)
    assert await _reset(pg_pool, resume_id) is True
    await project_to_graph(ctx, batch=10)
    assert not await _node_exists(neo4j_driver, resume_id)

    # What a clean re-parse does: a fresh resume.parsed outbox row.
    await _enqueue_resume_parsed(
        pg_pool, resume_id=resume_id, job_id=job_id, summary_seed=203
    )
    assert await project_to_graph(ctx, batch=10) == 1

    assert await _node_exists(neo4j_driver, resume_id)
    back = await stage1_coarse(neo4j_driver, job_id, k=10)
    assert resume_id in {c.resume_id for c in back}


@pytest.mark.asyncio
async def test_reset_then_degraded_parse_leaves_the_node_gone(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    """A degraded parse enqueues NO outbox row (resume_tasks.py), so without
    unproject-at-reset the stale node would stay ranked forever."""
    job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 303)
    assert await _reset(pg_pool, resume_id) is True
    await project_to_graph(ctx, batch=10)

    # Degraded parse: row goes parsed-degraded in Postgres, nothing enqueued.
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE resumes SET status = 'parsed', "
            "parsed = '{\"degraded\": true}'::jsonb, parsed_at = now() "
            "WHERE id = $1",
            resume_id,
        )
    assert await project_to_graph(ctx, batch=10) == 0

    assert not await _node_exists(neo4j_driver, resume_id)
    after = await stage1_coarse(neo4j_driver, job_id, k=10)
    assert resume_id not in {c.resume_id for c in after}


@pytest.mark.asyncio
async def test_reset_then_failed_parse_leaves_the_node_gone(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    _job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 404)
    assert await _reset(pg_pool, resume_id) is True
    await project_to_graph(ctx, batch=10)
    async with pg_pool.acquire() as conn:
        await resume_service.record_parse_failure(conn, resume_id, "boom")
    await project_to_graph(ctx, batch=10)
    assert not await _node_exists(neo4j_driver, resume_id)


@pytest.mark.asyncio
async def test_unproject_at_reset_spares_the_shared_skill_and_other_resumes(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 505)
    other = await _insert_resume(pg_pool, job_id)
    await _enqueue_resume_parsed(
        pg_pool, resume_id=other, job_id=job_id, summary_seed=606
    )
    await project_to_graph(ctx, batch=10)

    assert await _reset(pg_pool, resume_id) is True
    await project_to_graph(ctx, batch=10)

    assert not await _node_exists(neo4j_driver, resume_id)
    assert await _node_exists(neo4j_driver, other)
    async with neo4j_driver.session() as session:
        result = await session.run(
            "MATCH (s:Skill {canonical_key: 'python'}) RETURN count(s) AS n"
        )
        record = await result.single()
    assert record is not None
    assert record["n"] == 1


@pytest.mark.asyncio
async def test_refused_reset_leaves_the_node_projected(
    pg_pool: asyncpg.Pool, neo4j_driver: AsyncDriver
) -> None:
    """An in-flight row is refused: no outbox row, so the node stays."""
    _job_id, resume_id, ctx = await _project_one(pg_pool, neo4j_driver, 707)
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE resumes SET status = 'parsing' WHERE id = $1", resume_id
        )
    assert await _reset(pg_pool, resume_id) is False
    assert await project_to_graph(ctx, batch=10) == 0
    assert await _node_exists(neo4j_driver, resume_id)
