"""Integration (real Postgres) -- review fix B: reinstate must never replay a
``resume.parsed`` payload that a later reset has superseded.

``reinstate_resume`` replays the last DELIVERED ``resume.parsed`` for the row.
After a Regenerate or a Replace the row was reset (``resume.unprojected``), so
that payload describes the OLD document. Two ways it went wrong:

* Replace A -> B, withdraw while the parse is queued, the parse runs and skips
  projection (the row is withdrawn), then reinstate: A's skills were projected
  while Postgres holds B.
* A regenerate whose new parse ends degraded or failed, withdrawn meanwhile,
  then reinstate: the old payload was projected for a row that must stay out.

Contract: only a ``resume.parsed`` newer than the aggregate's latest
``resume.unprojected`` is replayed. When none qualifies and the row is cleanly
parsed, the candidate would silently fall out of ranking, so reinstate resets
the row for a re-parse and the ROUTE enqueues ``parse_resume``. A degraded or
failed row stays unprojected, and nothing is enqueued.
"""

from __future__ import annotations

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
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from testcontainers.postgres import PostgresContainer

from src.api.deps import Role, resolve_role
from src.api.routes import resumes as resumes_routes
from src.errors import AppError
from src.models.ddl import init_schema
from src.models.pool import get_db
from src.pipeline.parsing import MIME_TXT
from src.schemas import (
    CandidateInfo,
    CoverLetterParsed,
    ResumeCore,
    ResumeSkillDetail,
    ResumeSkillDetails,
)
from src.services import outbox_service, resume_service
from src.storage.blob_store import BlobStore
from src.worker.resume_tasks import parse_resume

PII_KEY = "b3VyLTMyLWJ5dGUtcGlpLWtleS1mb3ItdGVzdHM="
_OLD_FILE = b"Document A: Haskell developer, twenty years.\n"
_NEW_FILE = b"""Summary
Document B: backend engineer with a distributed systems background.

Experience
Senior Software Engineer at Acme Corp
2019 - Present
Built distributed systems in Python and Kubernetes.

Education
BSc Computer Science, Example University, 2015

Skills
Python, Kubernetes, PostgreSQL, Redis
"""
CORE_RESULT = ResumeCore(
    candidate=CandidateInfo(
        name="Regen Candidate",
        email="regen@example.org",
        phone="555-0100",
        location="Waterloo, ON",
    ),
    summary="Document B summary.",
    total_years_experience=6,
)
SKILLS_RESULT = ResumeSkillDetails(skills=[ResumeSkillDetail(name="Python", years=6)])
_STALE = {"marker": "OLD-A"}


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
def store(tmp_path: Path) -> BlobStore:
    return BlobStore(str(tmp_path))


def _build_app(pool: asyncpg.Pool, arq: MagicMock) -> FastAPI:
    app = FastAPI()
    app.include_router(resumes_routes.router)
    app.state.arq = arq

    async def _get_db_override() -> AsyncIterator[Any]:
        async with pool.acquire() as conn:
            yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[resolve_role] = lambda: Role.ADMIN

    @app.exception_handler(AppError)
    async def _h(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app


async def _seed_projected(pool: asyncpg.Pool, store: BlobStore) -> uuid.UUID:
    """A clean parsed row whose old document A was projected (delivered
    ``resume.parsed`` carrying the stale marker)."""
    async with pool.acquire() as conn:
        job_id = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ('t', 'raw') RETURNING id"
        )
    rid = uuid.uuid4()
    key = f"resumes/{rid}.txt"
    await store.put(key, _OLD_FILE)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO resumes (id, job_id, blob_key, original_filename,
                mime_type, file_size_bytes, sha256, consent_acknowledged,
                status, parsed, parsed_at)
            VALUES ($1, $2, $3, 'a.txt', $4, $5, $6, TRUE, 'parsed',
                    '{"degraded": false, "summary": "A"}'::jsonb, now())
            """,
            rid,
            job_id,
            key,
            MIME_TXT,
            len(_OLD_FILE),
            uuid.uuid4().hex,
        )
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=rid,
            event_type="resume.parsed",
            payload=_STALE,
        )
        await conn.execute("UPDATE outbox SET delivered_at = now()")
    return rid


async def _events(pool: asyncpg.Pool, rid: uuid.UUID) -> list[tuple[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT event_type, payload FROM outbox WHERE aggregate_id = $1 "
            "ORDER BY id",
            rid,
        )
    return [
        (r["event_type"], json.loads(r["payload"]) if r["payload"] else None)
        for r in rows
    ]


async def _row(pool: asyncpg.Pool, rid: uuid.UUID) -> asyncpg.Record:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM resumes WHERE id = $1", rid)
    assert row is not None
    return row


async def _withdraw(pool: asyncpg.Pool, rid: uuid.UUID) -> None:
    async with pool.acquire() as conn:
        assert await resume_service.withdraw_resume(
            conn,
            rid,
            reason=None,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test",
        )


async def _reinstate_via_route(
    pool: asyncpg.Pool, rid: uuid.UUID, arq: MagicMock
) -> Any:
    with patch(
        "src.services.pii.get_settings", return_value=SimpleNamespace(pii_key=PII_KEY)
    ):
        async with AsyncClient(
            transport=ASGITransport(app=_build_app(pool, arq)),
            base_url="http://test",
        ) as client:
            return await client.post(f"/resumes/{rid}/reinstate")


def _llm() -> MagicMock:
    async def _chat_json(messages: Any, schema: Any, **kwargs: Any) -> Any:
        if schema is ResumeCore:
            return CORE_RESULT
        if schema is ResumeSkillDetails:
            return SKILLS_RESULT
        if schema is CoverLetterParsed:
            return CoverLetterParsed()
        raise AssertionError(f"unexpected schema: {schema!r}")

    return MagicMock(chat_json=AsyncMock(side_effect=_chat_json))


async def _run_worker(pool: asyncpg.Pool, store: BlobStore, rid: uuid.UUID) -> str:
    async def _embed(texts: Any) -> list[list[float]]:
        return [[float(i) + 0.1] * 8 for i in range(len(texts))]

    ctx: dict[str, Any] = {
        "pg_pool": pool,
        "llm": _llm(),
        "embedder": MagicMock(embed=AsyncMock(side_effect=_embed)),
        "blob_store": store,
        "job_try": 1,
    }
    with patch(
        "src.services.pii.get_settings", return_value=SimpleNamespace(pii_key=PII_KEY)
    ):
        result: str = await parse_resume(ctx, str(rid))
    return result


@pytest.mark.asyncio
async def test_reinstate_after_replace_reparses_instead_of_replaying_a(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    rid = await _seed_projected(pg_pool, store)
    # Replace A -> B (resets the row, emits resume.unprojected)
    async with pg_pool.acquire() as conn:
        with patch(
            "src.services.pii.get_settings",
            return_value=SimpleNamespace(pii_key=PII_KEY),
        ):
            await resume_service.replace_resume_file(
                conn,
                store,
                rid,
                file=("b.txt", _NEW_FILE),
                consent_acknowledged=True,
                actor_kind="service",
                actor_user_id=None,
                actor_service="test",
            )
    # withdrawn while the parse is queued; the parse then runs and skips
    # projection because the row is withdrawn
    await _withdraw(pg_pool, rid)
    assert await _run_worker(pg_pool, store, rid) == "parsed"
    assert (await _row(pg_pool, rid))["status"] == "parsed"
    assert [e for e, _ in await _events(pg_pool, rid)] == [
        "resume.parsed",
        "resume.unprojected",
        "resume.withdrawn",
    ]

    arq = MagicMock(enqueue_job=AsyncMock())
    resp = await _reinstate_via_route(pg_pool, rid, arq)
    assert resp.status_code == 200, resp.text

    # A's payload was NOT replayed ...
    assert [p for e, p in await _events(pg_pool, rid) if e == "resume.parsed"] == [
        _STALE
    ]
    # ... the row was reset for a re-parse and the route queued it
    assert (await _row(pg_pool, rid))["status"] == "uploaded"
    arq.enqueue_job.assert_awaited_once_with("parse_resume", str(rid))

    # the fresh parse then projects normally, and it is B's, not A's
    assert await _run_worker(pg_pool, store, rid) == "parsed"
    parsed_events = [p for e, p in await _events(pg_pool, rid) if e == "resume.parsed"]
    assert len(parsed_events) == 2
    assert parsed_events[1] != _STALE
    assert "OLD-A" not in json.dumps(parsed_events[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["degraded", "failed"])
async def test_reinstate_after_a_degraded_or_failed_regenerate_stays_out(
    pg_pool: asyncpg.Pool, store: BlobStore, outcome: str
) -> None:
    rid = await _seed_projected(pg_pool, store)
    async with pg_pool.acquire() as conn:
        assert await resume_service.reset_for_reparse(
            conn,
            rid,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test",
        )
    await _withdraw(pg_pool, rid)
    # what the parse leaves behind when the new result is not projectable
    async with pg_pool.acquire() as conn:
        if outcome == "degraded":
            await conn.execute(
                "UPDATE resumes SET status = 'parsed', "
                "parsed = '{\"degraded\": true}'::jsonb, parsed_at = now() "
                "WHERE id = $1",
                rid,
            )
        else:
            await conn.execute(
                "UPDATE resumes SET status = 'failed', failure_reason = 'boom' "
                "WHERE id = $1",
                rid,
            )

    arq = MagicMock(enqueue_job=AsyncMock())
    resp = await _reinstate_via_route(pg_pool, rid, arq)
    assert resp.status_code == 200, resp.text

    assert [p for e, p in await _events(pg_pool, rid) if e == "resume.parsed"] == [
        _STALE
    ]
    assert (await _row(pg_pool, rid))["status"] == (
        "parsed" if outcome == "degraded" else "failed"
    )
    assert (await _row(pg_pool, rid))["withdrawn_at"] is None
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_reinstate_still_replays_a_payload_newer_than_the_last_reset(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    """Positive control: reset, a NEW delivered projection, withdraw, reinstate
    -> that newest payload is replayed and nothing is re-parsed."""
    rid = await _seed_projected(pg_pool, store)
    async with pg_pool.acquire() as conn:
        await resume_service.reset_for_reparse(
            conn,
            rid,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test",
        )
        await conn.execute(
            "UPDATE resumes SET status = 'parsed', "
            "parsed = '{\"degraded\": false}'::jsonb, parsed_at = now() "
            "WHERE id = $1",
            rid,
        )
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=rid,
            event_type="resume.parsed",
            payload={"marker": "NEW-B"},
        )
        await conn.execute("UPDATE outbox SET delivered_at = now()")
    await _withdraw(pg_pool, rid)

    arq = MagicMock(enqueue_job=AsyncMock())
    resp = await _reinstate_via_route(pg_pool, rid, arq)
    assert resp.status_code == 200, resp.text

    payloads = [p for e, p in await _events(pg_pool, rid) if e == "resume.parsed"]
    assert payloads[-1] == {"marker": "NEW-B"}
    assert (await _row(pg_pool, rid))["status"] == "parsed"
    arq.enqueue_job.assert_not_awaited()
