"""Integration test -- ``ResumeListItem.reparse_queued`` against a real Postgres.

S4 of the résumé regenerate work (PO decision 2026-12-07). A lazily queued
re-parse (S3) leaves the row ``status='parsed'`` with ``reparse_requested_at``
stamped AFTER ``parsed_at``. The list must say so, or the page cannot show a
"re-parse queued" pill and cannot keep polling. The flag is derived in the list
SQL: true iff ``status='parsed' AND reparse_requested_at >
COALESCE(parsed_at, '-infinity')``; a NULL stamp is FALSE (not NULL, not
dropped), the NULL-handling bug that bit S3 once.

``ResumeListItem.reparse_queued`` does not exist yet, so every test fails today.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from unittest.mock import patch

import asyncpg
import pytest
from testcontainers.postgres import PostgresContainer

from src.models.ddl import init_schema
from src.services import resume_service
from src.services.resume_service import list_for_job

TEST_PII_KEY = "integration-test-pii-key-do-not-use-in-prod"
T0 = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
LATER = T0 + dt.timedelta(minutes=5)
EARLIER = T0 - dt.timedelta(minutes=5)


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


@pytest.fixture(autouse=True)
def patched_pii_key() -> Iterator[None]:
    fake_settings = SimpleNamespace(pii_key=TEST_PII_KEY)
    with patch("src.services.pii.get_settings", return_value=fake_settings):
        yield


async def _insert_job(pool: asyncpg.Pool) -> uuid.UUID:
    async with pool.acquire() as conn:
        job_id: uuid.UUID = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ($1, $2) RETURNING id",
            "Senior Backend Engineer",
            "raw jd text (irrelevant to these tests)",
        )
    return job_id


async def _insert_resume(
    pool: asyncpg.Pool,
    job_id: uuid.UUID,
    *,
    status: str,
    parsed_at: dt.datetime | None,
    reparse_requested_at: dt.datetime | None,
) -> uuid.UUID:
    async with pool.acquire() as conn:
        resume_id: uuid.UUID = await conn.fetchval(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status,
                parsed, parsed_at, reparse_requested_at
            ) VALUES ($1, $2, 'resume.pdf', 'application/pdf', 1024, $3, TRUE,
                      $4, '{"degraded": false}'::jsonb, $5, $6)
            RETURNING id
            """,
            job_id,
            f"resumes/{uuid.uuid4()}.pdf",
            uuid.uuid4().hex * 2,
            status,
            parsed_at,
            reparse_requested_at,
        )
    return resume_id


# (id, status, parsed_at, reparse_requested_at, expected reparse_queued)
_CASES = [
    pytest.param("parsed", T0, LATER, True, id="parsed-stamped-after-parse"),
    pytest.param("parsed", T0, None, False, id="parsed-NULL-stamp-is-false"),
    pytest.param("parsed", T0, EARLIER, False, id="parsed-stamp-before-parse"),
    pytest.param("parsed", T0, T0, False, id="parsed-stamp-equals-parse-is-false"),
    pytest.param("parsed", None, LATER, True, id="parsed-NULL-parsed_at-stamped"),
    pytest.param("parsed", None, None, False, id="parsed-both-NULL"),
    pytest.param("failed", None, LATER, False, id="failed-is-not-queued"),
    pytest.param("failed", T0, LATER, False, id="failed-with-parsed_at-not-queued"),
    pytest.param("uploaded", None, LATER, False, id="uploaded-is-not-queued"),
    pytest.param("parsing", None, LATER, False, id="parsing-is-not-queued"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "parsed_at", "stamp", "expected"), _CASES)
async def test_reparse_queued_is_derived_from_status_and_the_stamp(
    pg_pool: asyncpg.Pool,
    status: str,
    parsed_at: dt.datetime | None,
    stamp: dt.datetime | None,
    expected: bool,
) -> None:
    job_id = await _insert_job(pg_pool)
    await _insert_resume(
        pg_pool,
        job_id,
        status=status,
        parsed_at=parsed_at,
        reparse_requested_at=stamp,
    )

    async with pg_pool.acquire() as conn:
        items = await list_for_job(conn, job_id=job_id)

    assert len(items) == 1
    # A strict bool: a NULL stamp must read False, never None.
    assert items[0].reparse_queued is expected


@pytest.mark.asyncio
async def test_a_mixed_job_flags_only_the_queued_rows(pg_pool: asyncpg.Pool) -> None:
    job_id = await _insert_job(pg_pool)
    queued = await _insert_resume(
        pg_pool, job_id, status="parsed", parsed_at=T0, reparse_requested_at=LATER
    )
    never = await _insert_resume(
        pg_pool, job_id, status="parsed", parsed_at=T0, reparse_requested_at=None
    )

    async with pg_pool.acquire() as conn:
        items = await list_for_job(conn, job_id=job_id)

    by_id = {i.id: i.reparse_queued for i in items}
    assert by_id == {queued: True, never: False}


@pytest.mark.asyncio
async def test_a_row_stamped_by_reparse_all_reads_as_queued(
    pg_pool: asyncpg.Pool,
) -> None:
    """End to end with the S3 service: stamp, then list."""
    job_id = await _insert_job(pg_pool)
    # parsed_at in the past so now() is strictly later than it.
    await _insert_resume(
        pg_pool, job_id, status="parsed", parsed_at=EARLIER, reparse_requested_at=None
    )

    async with pg_pool.acquire() as conn:
        await resume_service.stamp_reparse_all(
            conn,
            job_id,
            actor_kind="service",
            actor_user_id=None,
            actor_service="test-actor",
        )
        items = await list_for_job(conn, job_id=job_id)

    assert [i.reparse_queued for i in items] == [True]
