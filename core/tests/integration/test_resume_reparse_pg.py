"""Integration test — ``resume_service.reset_for_reparse`` against a real
Postgres (testcontainers), same conventions as
``test_resume_parse_claim_pg.py``.

None of ``resume_service.reset_for_reparse``, ``resume_service.
_RESET_FOR_REPARSE_SQL``, the ``resumes.reparse_requested_at`` column, or
``reconcile._SELECT_STALLED``'s ``GREATEST(...)`` staleness expression exist
yet on this branch — every test below fails today, either at
``AttributeError``/``UndefinedColumnError`` or on a plain assertion. RED half
of the TDD cycle.
"""

from __future__ import annotations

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
from src.services import resume_service
from src.worker import reconcile

RESUME_TEXT = "Summary\nExperienced backend engineer.\n"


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
    blob_key: str,
    status: str = "failed",
    failure_reason: str | None = "LLMUnavailableError: circuit breaker open",
    parsed: str | None = None,
    withdrawn_at: Any = None,
    reconcile_attempts: int | None = 2,
) -> uuid.UUID:
    data = RESUME_TEXT.encode("utf-8")
    async with pool.acquire() as conn:
        resume_id: uuid.UUID = await conn.fetchval(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status,
                failure_reason, parsed, parsed_at, withdrawn_at,
                reconcile_attempts
            ) VALUES (
                $1, $2, 'ada-lovelace.txt', $3, $4, $5, TRUE, $6,
                $7, $8::jsonb, CASE WHEN $8 IS NULL THEN NULL ELSE now() END,
                $9, $10
            )
            RETURNING id
            """,
            job_id,
            blob_key,
            MIME_TXT,
            len(data),
            hashlib.sha256(data).hexdigest(),
            status,
            failure_reason,
            parsed,
            withdrawn_at,
            reconcile_attempts,
        )
    return resume_id


async def _row(pool: asyncpg.Pool, resume_id: uuid.UUID) -> asyncpg.Record:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM resumes WHERE id = $1", resume_id)
    assert row is not None
    return row


async def _reset(conn: Any, resume_id: uuid.UUID) -> bool:
    """S1: the reset now carries the actor so the audit row and the
    ``resume.unprojected`` outbox row land in the same transaction."""
    return await resume_service.reset_for_reparse(
        conn,
        resume_id,
        actor_kind="service",
        actor_user_id=None,
        actor_service="test-actor",
    )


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


# ── reset_for_reparse: eligible rows ──────────────────────────────────────


@pytest.mark.asyncio
async def test_reset_for_reparse_resets_a_failed_row(pg_pool: asyncpg.Pool) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool, job_id, blob_key="resumes/a.txt", status="failed"
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is True
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "uploaded"
    assert row["failure_reason"] is None
    assert row["parsed"] is None
    assert row["parsed_at"] is None
    assert row["reconcile_attempts"] == 0
    assert row["reparse_requested_at"] is not None


@pytest.mark.asyncio
async def test_reset_for_reparse_resets_a_degraded_parsed_row(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/b.txt",
        status="parsed",
        failure_reason=None,
        parsed='{"degraded": true, "degradation_reason": "skills fallback"}',
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is True
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "uploaded"
    assert row["parsed"] is None


# ── reset_for_reparse: ineligible rows, untouched ─────────────────────────


@pytest.mark.asyncio
async def test_reset_for_reparse_resets_a_clean_parsed_row(
    pg_pool: asyncpg.Pool,
) -> None:
    """FLIPPED (was ``..._refuses_a_clean_parsed_row``). The PO reversed the
    "a clean parse is not re-parseable" rule: DECISION-LOG 2026-12-07 (§3, last
    row). A clean parse is now regenerable; the ranked node is unprojected by
    the outbox row asserted in the tests below, not left stale."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/c.txt",
        status="parsed",
        failure_reason=None,
        parsed='{"degraded": false}',
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is True
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "uploaded"
    assert row["parsed"] is None
    assert row["parsed_at"] is None
    assert row["failure_reason"] is None
    assert row["reconcile_attempts"] == 0
    assert row["reparse_requested_at"] is not None


@pytest.mark.asyncio
async def test_reset_for_reparse_refuses_a_withdrawn_failed_row(
    pg_pool: asyncpg.Pool,
) -> None:
    import datetime as dt

    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/d.txt",
        status="failed",
        withdrawn_at=dt.datetime.now(dt.UTC),
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is False
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_reset_for_reparse_refuses_an_in_flight_uploaded_row(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/e.txt",
        status="uploaded",
        failure_reason=None,
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is False
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "uploaded"


@pytest.mark.asyncio
async def test_reset_for_reparse_refuses_an_in_flight_parsing_row(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/f.txt",
        status="parsing",
        failure_reason=None,
    )

    async with pg_pool.acquire() as conn:
        result = await _reset(conn, resume_id)

    assert result is False
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "parsing"


# ── the reset row must actually be usable by the parse state machine ─────


@pytest.mark.asyncio
async def test_after_reset_the_state_machine_accepts_the_row(
    pg_pool: asyncpg.Pool,
) -> None:
    """Proves the reset row is not just cosmetically 'uploaded' — it can
    actually be claimed and can actually record a subsequent failure, exactly
    the same path a fresh upload takes."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool, job_id, blob_key="resumes/g.txt", status="failed"
    )

    async with pg_pool.acquire() as conn:
        reset_ok = await _reset(conn, resume_id)
    assert reset_ok is True

    async with pg_pool.acquire() as conn:
        claimed = await resume_service.claim_parsing(conn, resume_id)
    assert claimed is True

    async with pg_pool.acquire() as conn:
        await resume_service.record_parse_failure(conn, resume_id, "still broken")

    row = await _row(pg_pool, resume_id)
    assert row["status"] == "failed"
    assert row["failure_reason"] == "still broken"


# ── reconciler: a fresh re-parse must not be immediately re-queued ───────


@pytest.mark.asyncio
async def test_reconciler_skips_a_fresh_reparse_of_an_old_row(
    pg_pool: asyncpg.Pool,
) -> None:
    """The double-enqueue guard the spec calls out: ``uploaded_at`` is 2h old
    (would trip the 30-minute stall window on its own), but
    ``reparse_requested_at`` is fresh — the reconciler must not pick this row
    up while the user's own re-parse is still in flight."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool, job_id, blob_key="resumes/h.txt", status="failed"
    )
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE resumes SET uploaded_at = now() - interval '2 hours' "
            "WHERE id = $1",
            resume_id,
        )
        reset_ok = await _reset(conn, resume_id)
    assert reset_ok is True

    async with pg_pool.acquire() as conn:
        rows = await conn.fetch(reconcile._SELECT_STALLED)
    assert resume_id not in {r["id"] for r in rows}


@pytest.mark.asyncio
async def test_reconciler_does_pick_up_a_row_stale_on_both_timestamps(
    pg_pool: asyncpg.Pool,
) -> None:
    """Once BOTH ``uploaded_at`` and ``reparse_requested_at`` are old, the row
    really is stranded again and the reconciler must still catch it."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool, job_id, blob_key="resumes/i.txt", status="failed"
    )
    async with pg_pool.acquire() as conn:
        reset_ok = await _reset(conn, resume_id)
        assert reset_ok is True
        await conn.execute(
            "UPDATE resumes SET uploaded_at = now() - interval '2 hours', "
            "reparse_requested_at = now() - interval '2 hours', "
            "status = 'uploaded' "
            "WHERE id = $1",
            resume_id,
        )

    async with pg_pool.acquire() as conn:
        rows = await conn.fetch(reconcile._SELECT_STALLED)
    assert resume_id in {r["id"] for r in rows}


# ── S1: facts the reset must NOT touch, and what it must write ────────────


async def _seed_downstream(
    pool: asyncpg.Pool, job_id: uuid.UUID, rid: uuid.UUID
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO shortlist_entries
                (job_id, resume_id, rank, score_final, score_breakdown, evidence,
                 pipeline_meta)
            VALUES ($1, $2, 1, 0.5, '{}'::jsonb, '[]'::jsonb, '{}'::jsonb)
            """,
            job_id,
            rid,
        )
        await conn.execute(
            """
            INSERT INTO decision_records
                (job_id, resume_id, decision, rationale, decided_by,
                 decided_by_role)
            VALUES ($1, $2, 'accept', 'strong backend fit overall', 'hm', 'recruiter')
            """,
            job_id,
            rid,
        )
        await conn.execute(
            "INSERT INTO interview_questions (job_id, resume_id, status) "
            "VALUES ($1, $2, 'ready')",
            job_id,
            rid,
        )


@pytest.mark.asyncio
async def test_clean_reset_leaves_recruiter_facts_and_downstream_rows_untouched(
    pg_pool: asyncpg.Pool,
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/keep.txt",
        status="parsed",
        failure_reason=None,
        parsed='{"degraded": false}',
    )
    async with pg_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE resumes SET
                candidate_name = $2, candidate_email_hash = 'abc123hash',
                work_authorization = 'eligible', internal_apsa = TRUE,
                internal_cupe = TRUE, cover_letter_blob_key = 'cover_letters/x.txt',
                cover_letter_text = $3, cover_letter_parsed = '{"k": 1}'::jsonb,
                cover_letter_sha256 = 'cafe'
            WHERE id = $1
            """,
            resume_id,
            b"enc-name",
            b"enc-cover",
        )
    await _seed_downstream(pg_pool, job_id, resume_id)
    before = await _row(pg_pool, resume_id)

    async with pg_pool.acquire() as conn:
        assert await _reset(conn, resume_id) is True

    after = await _row(pg_pool, resume_id)
    kept = (
        "candidate_name",
        "candidate_email",
        "candidate_phone",
        "candidate_email_hash",
        "work_authorization",
        "internal_apsa",
        "internal_cupe",
        "cover_letter_blob_key",
        "cover_letter_text",
        "cover_letter_parsed",
        "cover_letter_sha256",
        "withdrawn_at",
        "withdrawal_reason",
        "blob_key",
        "original_filename",
        "sha256",
        "uploaded_at",
        "consent_acknowledged",
    )
    for col in kept:
        assert after[col] == before[col], f"{col} must survive a reset"
    async with pg_pool.acquire() as conn:
        for table in ("shortlist_entries", "decision_records", "interview_questions"):
            n = await conn.fetchval(
                f"SELECT count(*) FROM {table} WHERE resume_id = $1", resume_id
            )
            assert n == 1, f"{table} row must be unchanged by a reset"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "parsed", "failure_reason"),
    [
        ("parsed", '{"degraded": false}', None),
        ("parsed", '{"degraded": true}', None),
        ("failed", None, "LLMUnavailableError: down"),
    ],
)
async def test_reset_writes_exactly_one_unprojected_outbox_row(
    pg_pool: asyncpg.Pool, status: str, parsed: str | None, failure_reason: str | None
) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/o.txt",
        status=status,
        failure_reason=failure_reason,
        parsed=parsed,
    )
    async with pg_pool.acquire() as conn:
        assert await _reset(conn, resume_id) is True
        rows = await conn.fetch(
            "SELECT aggregate, aggregate_id, event_type, delivered_at "
            "FROM outbox WHERE aggregate_id = $1",
            resume_id,
        )
    assert len(rows) == 1
    assert rows[0]["aggregate"] == "resume"
    assert rows[0]["event_type"] == "resume.unprojected"
    assert rows[0]["delivered_at"] is None


@pytest.mark.asyncio
async def test_reset_writes_one_pii_free_audit_row(pg_pool: asyncpg.Pool) -> None:
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/a1.txt",
        status="parsed",
        failure_reason=None,
        parsed='{"degraded": false}',
    )
    async with pg_pool.acquire() as conn:
        assert await _reset(conn, resume_id) is True
        rows = await conn.fetch(
            "SELECT * FROM audit_log WHERE subject_id = $1", resume_id
        )
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "reparse_resume"
    assert row["subject_type"] == "resume"
    assert row["actor_kind"] == "service"
    assert row["actor_service"] == "test-actor"
    blob = " ".join(str(v) for v in row.values())
    assert "ada-lovelace" not in blob, "no filename (often a candidate name)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "withdrawn"),
    [("uploaded", False), ("parsing", False), ("failed", True), ("parsed", True)],
)
async def test_refused_reset_writes_no_outbox_or_audit_row(
    pg_pool: asyncpg.Pool, status: str, withdrawn: bool
) -> None:
    import datetime as dt

    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/r.txt",
        status=status,
        failure_reason=None,
        parsed='{"degraded": false}' if status == "parsed" else None,
        withdrawn_at=dt.datetime.now(dt.UTC) if withdrawn else None,
    )
    async with pg_pool.acquire() as conn:
        assert await _reset(conn, resume_id) is False
        n_outbox = await conn.fetchval(
            "SELECT count(*) FROM outbox WHERE aggregate_id = $1", resume_id
        )
        n_audit = await conn.fetchval(
            "SELECT count(*) FROM audit_log WHERE subject_id = $1", resume_id
        )
    assert n_outbox == 0
    assert n_audit == 0
    row = await _row(pg_pool, resume_id)
    assert row["status"] == status
    if withdrawn:
        assert row["withdrawn_at"] is not None


@pytest.mark.asyncio
async def test_reset_is_atomic_outbox_failure_rolls_back_the_reset(
    pg_pool: asyncpg.Pool,
) -> None:
    """If the outbox write fails the row must NOT be left reset (a reset with
    no unproject would strand a stale ranked node): one transaction."""
    job_id = await _insert_job(pg_pool)
    resume_id = await _insert_resume(
        pg_pool,
        job_id,
        blob_key="resumes/t.txt",
        status="parsed",
        failure_reason=None,
        parsed='{"degraded": false}',
    )
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "ALTER TABLE outbox ADD CONSTRAINT outbox_no_unproject "
            "CHECK (event_type <> 'resume.unprojected') NOT VALID"
        )
    try:
        async with pg_pool.acquire() as conn:
            with pytest.raises(asyncpg.PostgresError):
                await _reset(conn, resume_id)
    finally:
        async with pg_pool.acquire() as conn:
            await conn.execute("ALTER TABLE outbox DROP CONSTRAINT outbox_no_unproject")
    row = await _row(pg_pool, resume_id)
    assert row["status"] == "parsed"
    assert row["parsed"] is not None
