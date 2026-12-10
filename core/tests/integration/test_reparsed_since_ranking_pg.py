"""Integration test (real Postgres) — S2, the derived "out of date" marker.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row): a shortlist
is KEPT when a résumé is re-parsed after it was generated, and is marked out of
date. No column: the marker is derived. ``shortlist_service.
count_reparsed_since_ranking(conn, job_id)`` counts the job's résumés with
``withdrawn_at IS NULL`` and ``reparse_requested_at > max(shortlist_entries.
generated_at)``; it is 0 when the job has no shortlist entries.

None of that function exists yet, so every test below fails today with
``AttributeError`` on ``shortlist_service``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import asyncpg
import pytest
from testcontainers.postgres import PostgresContainer

from src.models.ddl import init_schema
from src.pipeline.parsing import MIME_TXT
from src.services import resume_service, shortlist_service

_T0 = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)
_GENERATED = _T0
_BEFORE = _T0 - dt.timedelta(hours=1)
_AFTER = _T0 + dt.timedelta(hours=1)


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine") as pg:
        yield re.sub(r"\+\w+", "", pg.get_connection_url(), count=1)


@pytest.fixture
async def pg_pool(pg_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=1, max_size=5)
    await init_schema(pool)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE jobs, outbox, audit_log CASCADE")
    try:
        yield pool
    finally:
        await pool.close()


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
    reparse_requested_at: dt.datetime | None = None,
    withdrawn_at: dt.datetime | None = None,
    parsed_at: dt.datetime | None = None,
) -> uuid.UUID:
    # A realistic default: the parse finished just after it was requested (or,
    # for a row never re-parsed, well before the shortlist). The old default,
    # wall-clock now(), put every parse days AFTER the fixed _GENERATED time,
    # contradicting e.g. "the re-parse preceded generation".
    if parsed_at is None:
        parsed_at = (
            reparse_requested_at + dt.timedelta(minutes=1)
            if reparse_requested_at is not None
            else _BEFORE - dt.timedelta(hours=1)
        )
    key = f"resumes/{uuid.uuid4()}.txt"
    data = key.encode("utf-8")
    async with pool.acquire() as conn:
        resume_id: uuid.UUID = await conn.fetchval(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status,
                parsed, parsed_at, reparse_requested_at, withdrawn_at
            ) VALUES (
                $1, $2, 'ada-lovelace.txt', $3, $4, $5, TRUE, $6,
                '{"degraded": false}'::jsonb, $9, $7, $8
            )
            RETURNING id
            """,
            job_id,
            key,
            MIME_TXT,
            len(data),
            hashlib.sha256(data).hexdigest(),
            status,
            reparse_requested_at,
            withdrawn_at,
            parsed_at,
        )
    return resume_id


async def _insert_shortlist_entry(
    pool: asyncpg.Pool,
    job_id: uuid.UUID,
    resume_id: uuid.UUID,
    *,
    rank: int = 1,
    generated_at: dt.datetime = _GENERATED,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO shortlist_entries (
                job_id, resume_id, rank, score_final, score_breakdown,
                evidence, pipeline_meta, generated_at
            ) VALUES ($1, $2, $3, 0.5, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, $4)
            """,
            job_id,
            resume_id,
            rank,
            generated_at,
        )


async def _count(pool: asyncpg.Pool, job_id: uuid.UUID) -> Any:
    async with pool.acquire() as conn:
        return await shortlist_service.count_reparsed_since_ranking(conn, job_id)


@pytest.mark.asyncio
async def test_count_is_zero_when_the_job_has_no_shortlist(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)

    assert await _count(pg_pool, job_id) == 0


@pytest.mark.asyncio
async def test_count_is_zero_when_the_reparse_preceded_generation(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(pg_pool, job_id, reparse_requested_at=_BEFORE)
    await _insert_shortlist_entry(pg_pool, job_id, resume_id)

    assert await _count(pg_pool, job_id) == 0


@pytest.mark.asyncio
async def test_count_is_zero_when_the_resume_was_never_reparsed(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(pg_pool, job_id, reparse_requested_at=None)
    await _insert_shortlist_entry(pg_pool, job_id, resume_id)

    assert await _count(pg_pool, job_id) == 0


@pytest.mark.asyncio
async def test_count_counts_a_reparse_after_generation(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    stale = await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
    fresh = await _insert_resume(pg_pool, job_id, reparse_requested_at=_BEFORE)
    await _insert_shortlist_entry(pg_pool, job_id, stale, rank=1)
    await _insert_shortlist_entry(pg_pool, job_id, fresh, rank=2)

    assert await _count(pg_pool, job_id) == 1


@pytest.mark.asyncio
async def test_count_counts_every_reparsed_resume(pg_pool: asyncpg.Pool) -> None:
    job_id = await _insert_job(pg_pool)
    ids = [
        await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
        for _ in range(3)
    ]
    await _insert_shortlist_entry(pg_pool, job_id, ids[0])

    assert await _count(pg_pool, job_id) == 3


@pytest.mark.asyncio
async def test_count_compares_against_the_latest_generation(
    pg_pool: asyncpg.Pool,
) -> None:
    """max(generated_at), not min: a re-parse between two entries'
    timestamps is still older than the newest entry."""
    job_id = await _insert_job(pg_pool)
    a = await _insert_resume(pg_pool, job_id, reparse_requested_at=_T0)
    b = await _insert_resume(pg_pool, job_id, reparse_requested_at=None)
    await _insert_shortlist_entry(
        pg_pool, job_id, a, rank=1, generated_at=_T0 - dt.timedelta(minutes=30)
    )
    await _insert_shortlist_entry(
        pg_pool, job_id, b, rank=2, generated_at=_T0 + dt.timedelta(minutes=30)
    )

    assert await _count(pg_pool, job_id) == 0


@pytest.mark.asyncio
async def test_count_excludes_withdrawn_resumes(pg_pool: asyncpg.Pool) -> None:
    job_id = await _insert_job(pg_pool)
    withdrawn = await _insert_resume(
        pg_pool, job_id, reparse_requested_at=_AFTER, withdrawn_at=_AFTER
    )
    live = await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
    await _insert_shortlist_entry(pg_pool, job_id, withdrawn, rank=1)
    await _insert_shortlist_entry(pg_pool, job_id, live, rank=2)

    assert await _count(pg_pool, job_id) == 1


@pytest.mark.asyncio
async def test_count_excludes_other_jobs(pg_pool: asyncpg.Pool) -> None:
    job_a = await _insert_job(pg_pool)
    job_b = await _insert_job(pg_pool)
    a1 = await _insert_resume(pg_pool, job_a, reparse_requested_at=_BEFORE)
    await _insert_resume(pg_pool, job_b, reparse_requested_at=_AFTER)
    await _insert_shortlist_entry(pg_pool, job_a, a1)

    # job B's re-parse neither counts for A nor is measured against A's
    # shortlist; B has no shortlist of its own, so it is 0 too.
    assert await _count(pg_pool, job_a) == 0
    assert await _count(pg_pool, job_b) == 0


@pytest.mark.asyncio
async def test_count_for_a_job_ignores_another_jobs_generation_time(
    pg_pool: asyncpg.Pool,
) -> None:
    job_a = await _insert_job(pg_pool)
    job_b = await _insert_job(pg_pool)
    a1 = await _insert_resume(pg_pool, job_a, reparse_requested_at=_AFTER)
    b1 = await _insert_resume(pg_pool, job_b, reparse_requested_at=None)
    await _insert_shortlist_entry(pg_pool, job_a, a1, generated_at=_T0)
    # B's shortlist is generated much LATER; it must not hide A's stale marker.
    await _insert_shortlist_entry(
        pg_pool, job_b, b1, generated_at=_T0 + dt.timedelta(days=30)
    )

    assert await _count(pg_pool, job_a) == 1


@pytest.mark.asyncio
async def test_a_reset_after_a_shortlist_makes_the_count_one(
    pg_pool: asyncpg.Pool,
) -> None:
    """S1 stamps ``reparse_requested_at = now()`` on every reset, so a
    regenerate of a parsed row after a shortlist reads as one out-of-date
    résumé."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(pg_pool, job_id, status="parsed")
    await _insert_shortlist_entry(
        pg_pool,
        job_id,
        resume_id,
        generated_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
    )
    assert await _count(pg_pool, job_id) == 0

    async with pg_pool.acquire() as conn:
        result = await resume_service.reset_for_reparse(
            conn,
            resume_id,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test-actor",
        )
    assert result is True

    # REVIEW FIX D (deliberate spec change): the row is only QUEUED after the
    # reset (status 'uploaded'), so it is not counted yet. It counts once its
    # re-parse has finished.
    assert await _count(pg_pool, job_id) == 0
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE resumes SET status = 'parsed', parsed = '{\"degraded\": false}', "
            "parsed_at = now() WHERE id = $1",
            resume_id,
        )
    assert await _count(pg_pool, job_id) == 1


# ── review fix D: a row that is only queued or in flight is not counted ────


async def _set(pool: asyncpg.Pool, resume_id: uuid.UUID, sql: str, *args: Any) -> None:
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE resumes SET {sql} WHERE id = $1", resume_id, *args)


@pytest.mark.asyncio
async def test_a_row_that_is_only_stamped_is_not_counted_until_it_is_parsed_again(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
    await _insert_shortlist_entry(pg_pool, job_id, rid)
    # Re-parse all stamped it (_AFTER > _GENERATED) but the OLD parse is still
    # the current one: parsed_at is before the stamp.
    await _set(pg_pool, rid, "parsed_at = $2", _BEFORE)
    assert await _count(pg_pool, job_id) == 0

    # The re-parse finishes: parsed_at is now after both the stamp and the
    # shortlist.
    await _set(pg_pool, rid, "parsed_at = $2", _AFTER + dt.timedelta(minutes=5))
    assert await _count(pg_pool, job_id) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["uploaded", "parsing"])
async def test_a_row_in_flight_is_not_counted(
    pg_pool: asyncpg.Pool, status: str
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
    other = await _insert_resume(pg_pool, job_id, reparse_requested_at=_AFTER)
    await _insert_shortlist_entry(pg_pool, job_id, other)
    await _set(pg_pool, rid, "status = $2::resume_status, parsed_at = NULL", status)
    # only the finished one counts
    assert await _count(pg_pool, job_id) == 1


# ── hand-drive finding 2026-12-10: a ranking that ran while a re-parse was ──
# ── still in flight is out of date once that re-parse finishes            ──


@pytest.mark.asyncio
async def test_a_reparse_that_finishes_after_a_mid_flight_ranking_is_counted(
    pg_pool: asyncpg.Pool,
) -> None:
    """Re-parse all, then Generate shortlist straight away: the ranking is
    written while the row is still parsing, so it used the OLD parse. Its
    stamp precedes generated_at, but the parse finished after it. Seen live on
    the stress stack: requested 16:24:32, ranked 16:26:27, parsed 16:31:16,
    and the banner said nothing."""
    job_id = await _insert_job(pg_pool)
    rid = await _insert_resume(
        pg_pool, job_id, reparse_requested_at=_BEFORE, parsed_at=_AFTER
    )
    await _insert_shortlist_entry(pg_pool, job_id, rid)

    assert await _count(pg_pool, job_id) == 1


@pytest.mark.asyncio
async def test_a_reparse_that_finished_before_the_ranking_is_not_counted(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _insert_resume(
        pg_pool,
        job_id,
        reparse_requested_at=_BEFORE,
        parsed_at=_GENERATED - dt.timedelta(minutes=1),
    )
    await _insert_shortlist_entry(pg_pool, job_id, rid)

    assert await _count(pg_pool, job_id) == 0


@pytest.mark.asyncio
async def test_a_first_parse_after_the_ranking_is_not_a_reparse(
    pg_pool: asyncpg.Pool,
) -> None:
    """A row never re-parsed (no stamp) whose ONLY parse finished after the
    ranking is not "re-parsed since this ranking": the marker is about
    re-parses, not every late arrival."""
    job_id = await _insert_job(pg_pool)
    rid = await _insert_resume(
        pg_pool, job_id, reparse_requested_at=None, parsed_at=_AFTER
    )
    other = await _insert_resume(pg_pool, job_id)
    await _insert_shortlist_entry(pg_pool, job_id, other)

    assert await _count(pg_pool, job_id) == 0
    assert rid != other
