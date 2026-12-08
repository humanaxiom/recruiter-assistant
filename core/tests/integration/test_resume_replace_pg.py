"""Integration (real Postgres + a real filesystem ``BlobStore`` on ``tmp_path``)
-- S5, Replace.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md section 3, last row): a
writer swaps a résumé's FILE and keeps the record. ``POST /resumes/{id}/replace``
validates, writes the new blob under a NEW key ``resumes/{id}-{uuid4}.{ext}``,
then in ONE transaction locks the row, refuses what it must, swaps the file
columns, writes one ``replace_resume`` audit row (no filename) and one
``resume.unprojected`` outbox row; after commit it deletes the old blob (and the
old cover blob if the cover was replaced) and enqueues ``parse_resume``.

The unit suites pin the order with a scripted connection. Only a real database
can prove the things below: the swapped columns, that a refusal leaves the row
BYTE-identical, that audit + outbox + UPDATE really share one transaction
(identical ``xmin``), that the ``UNIQUE (job_id, sha256)`` race is a 409 and
leaves no orphan blob, and the cover swap/keep rules.

Judgment call pinned here: a cover FILE replaces the pasted text (and vice
versa) -- the worker prefers the blob over the text, so leaving the other
source behind would parse a stale cover.
"""

from __future__ import annotations

import asyncio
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
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from testcontainers.postgres import PostgresContainer

from src.api.deps import Role, get_arq, resolve_role
from src.api.routes import resumes as resumes_routes
from src.errors import AppError
from src.models.ddl import init_schema
from src.models.pool import get_db
from src.pipeline.parsing import MIME_TXT
from src.services import resume_service, shortlist_service
from src.storage.blob_store import BlobNotFound, BlobStore, get_blob_store

TEST_PII_KEY = "integration-test-pii-key-do-not-use-in-prod"
_OLD_NAME = "old-testy-mctestface.txt"
_OLD = b"Testy McTestface, the OLD file.\n"
_NEW = b"Testy McTestface, the NEW file with ten years of Python.\n"
_OLD_COVER = b"Dear team, the old cover letter.\n"
_NEW_COVER = b"Dear team, the NEW cover letter.\n"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine") as pg:
        yield re.sub(r"\+\w+", "", pg.get_connection_url(), count=1)


@pytest.fixture
async def pg_pool(pg_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=2, max_size=8)
    await init_schema(pool)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE jobs, outbox, audit_log CASCADE")
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture(autouse=True)
def patched_pii_key() -> Iterator[None]:
    fake_settings = SimpleNamespace(pii_key=TEST_PII_KEY)
    with patch("src.services.pii.get_settings", return_value=fake_settings):
        yield


@pytest.fixture
def store(tmp_path: Path) -> BlobStore:
    return BlobStore(str(tmp_path))


def _files(tmp_path: Path) -> list[str]:
    return sorted(
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
    )


def _build_app(pool: asyncpg.Pool, store: BlobStore, arq: MagicMock) -> FastAPI:
    app = FastAPI()
    app.include_router(resumes_routes.router)

    async def _get_db_override() -> AsyncIterator[Any]:
        async with pool.acquire() as conn:
            yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[get_blob_store] = lambda: store
    app.dependency_overrides[get_arq] = lambda: arq
    app.dependency_overrides[resolve_role] = lambda: Role.ADMIN

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app


def _arq() -> MagicMock:
    return MagicMock(enqueue_job=AsyncMock())


async def _insert_job(pool: asyncpg.Pool) -> uuid.UUID:
    async with pool.acquire() as conn:
        job_id: uuid.UUID = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ($1, $2) RETURNING id",
            "Senior Backend Engineer",
            "Build the ranking pipeline end to end.",
        )
    return job_id


async def _seed(
    pool: asyncpg.Pool,
    store: BlobStore,
    job_id: uuid.UUID,
    *,
    data: bytes = _OLD,
    ext: str = "txt",
    status: str = "parsed",
    withdrawn: bool = False,
    cover_blob: bool = False,
    cover_text: str | None = None,
) -> uuid.UUID:
    rid = uuid.uuid4()
    key = f"resumes/{rid}.{ext}"
    await store.put(key, data)
    cover_key: str | None = None
    if cover_blob:
        cover_key = f"cover_letters/{uuid.uuid4()}.txt"
        await store.put(cover_key, _OLD_COVER)
    parsed = status == "parsed"
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO resumes (
                id, job_id, blob_key, original_filename, mime_type,
                file_size_bytes, sha256, consent_acknowledged, status,
                failure_reason, parsed, parsed_at, uploaded_by,
                candidate_name, candidate_email_hash, work_authorization,
                internal_apsa, internal_cupe, cover_letter_blob_key,
                cover_letter_text, cover_letter_parsed, withdrawn_at,
                withdrawal_reason, reconcile_attempts
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, TRUE, $8,
                $9, $10::jsonb, CASE WHEN $11 THEN now() ELSE NULL END, 'alice',
                pgp_sym_encrypt('Testy McTestface', $12), 'abc123hash', 'eligible',
                TRUE, TRUE, $13,
                CASE WHEN $14::text IS NULL THEN NULL
                     ELSE pgp_sym_encrypt($14::text, $12) END,
                '{"k": 1}'::jsonb, $15, $16, $17
            )
            """,
            rid,
            job_id,
            key,
            _OLD_NAME,
            "application/pdf" if ext == "pdf" else MIME_TXT,
            len(data),
            hashlib.sha256(data).hexdigest(),
            status,
            "LLMUnavailableError: down" if status == "failed" else None,
            '{"degraded": false}' if parsed else None,
            parsed,
            TEST_PII_KEY,
            cover_key,
            cover_text,
            dt.datetime(2026, 12, 1, tzinfo=dt.UTC) if withdrawn else None,
            "withdrawn by a writer" if withdrawn else None,
            2 if status == "failed" else 0,
        )
    return rid


async def _row(pool: asyncpg.Pool, rid: uuid.UUID) -> dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM resumes WHERE id = $1", rid)
    assert row is not None
    return dict(row)


async def _post(
    app: FastAPI,
    rid: uuid.UUID,
    *,
    name: str = "new-testy-mctestface.txt",
    data: bytes = _NEW,
    consent: str = "true",
    cover_file: tuple[str, bytes, str] | None = None,
    cover_text: str | None = None,
) -> Any:
    files: dict[str, tuple[str, bytes, str]] = {"file": (name, data, "text/plain")}
    if cover_file is not None:
        files["cover_letter_file"] = cover_file
    form: dict[str, str] = {"consent_acknowledged": consent}
    if cover_text is not None:
        form["cover_letter_text"] = cover_text
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(f"/resumes/{rid}/replace", files=files, data=form)


async def _count(pool: asyncpg.Pool, sql: str, *args: Any) -> int:
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, *args))


# ── the swap ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["parsed", "failed"])
async def test_replace_swaps_the_file_columns_and_requeues(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path, status: str
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, status=status)
    before = await _row(pg_pool, rid)
    arq = _arq()
    app = _build_app(pg_pool, store, arq)

    resp = await _post(app, rid)

    assert resp.status_code == 202, resp.text
    assert resp.json() == {"id": str(rid), "status": "queued"}
    after = await _row(pg_pool, rid)
    assert after["blob_key"] != before["blob_key"]
    assert re.fullmatch(rf"resumes/{rid}-{_UUID}\.txt", after["blob_key"])
    assert after["original_filename"] == "new-testy-mctestface.txt"
    assert after["mime_type"] == MIME_TXT
    assert after["file_size_bytes"] == len(_NEW)
    assert after["sha256"] == hashlib.sha256(_NEW).hexdigest()
    assert after["status"] == "uploaded"
    assert after["failure_reason"] is None
    assert after["parsed"] is None
    assert after["parsed_at"] is None
    assert after["reconcile_attempts"] == 0
    assert after["reparse_requested_at"] is not None
    arq.enqueue_job.assert_awaited_once_with("parse_resume", str(rid))


@pytest.mark.asyncio
async def test_the_old_blob_is_gone_and_the_new_one_is_present(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    old_key = (await _row(pg_pool, rid))["blob_key"]

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)

    assert resp.status_code == 202
    new_key = (await _row(pg_pool, rid))["blob_key"]
    assert _files(tmp_path) == [new_key]
    assert not (tmp_path / old_key).exists()
    assert await store.get(new_key) == _NEW


@pytest.mark.asyncio
async def test_a_different_type_changes_the_key_extension_and_mime(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, ext="pdf")

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)

    assert resp.status_code == 202
    after = await _row(pg_pool, rid)
    assert after["blob_key"].endswith(".txt")
    assert after["mime_type"] == MIME_TXT
    assert _files(tmp_path) == [after["blob_key"]]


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
async def test_recruiter_facts_and_downstream_rows_are_untouched(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(
        pg_pool, store, job_id, cover_blob=True, cover_text="Dear team, pasted."
    )
    await _seed_downstream(pg_pool, job_id, rid)
    before = await _row(pg_pool, rid)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)
    assert resp.status_code == 202

    after = await _row(pg_pool, rid)
    kept = (
        "id",
        "job_id",
        "consent_acknowledged",
        "uploaded_by",
        "uploaded_at",
        "candidate_name",
        "candidate_email",
        "candidate_phone",
        "candidate_email_hash",
        "work_authorization",
        "internal_apsa",
        "internal_cupe",
        "withdrawn_at",
        "withdrawal_reason",
        "cover_letter_blob_key",
        "cover_letter_text",
        "cover_letter_parsed",
        "cover_letter_sha256",
    )
    for col in kept:
        assert after[col] == before[col], f"{col} must survive a replace"
    for table in ("shortlist_entries", "decision_records", "interview_questions"):
        n = await _count(
            pg_pool, f"SELECT count(*) FROM {table} WHERE resume_id = $1", rid
        )
        assert n == 1, f"{table} row must be unchanged by a replace"


# ── audit + outbox, in the same transaction ───────────────────────────────


@pytest.mark.asyncio
async def test_exactly_one_outbox_row_and_one_audit_row_in_the_same_transaction(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)
    assert resp.status_code == 202

    async with pg_pool.acquire() as conn:
        outbox = await conn.fetch(
            "SELECT event_type, aggregate, payload::text AS payload, delivered_at, "
            "xmin::text AS xmin FROM outbox WHERE aggregate_id = $1",
            rid,
        )
        audit = await conn.fetch(
            "SELECT action, subject_type, subject_id, details::text AS details, "
            "xmin::text AS xmin FROM audit_log WHERE subject_id = $1",
            rid,
        )
        res_xmin = await conn.fetchval(
            "SELECT xmin::text FROM resumes WHERE id = $1", rid
        )
    assert len(outbox) == 1
    assert outbox[0]["event_type"] == "resume.unprojected"
    assert outbox[0]["aggregate"] == "resume"
    assert json.loads(outbox[0]["payload"]) == {}
    assert outbox[0]["delivered_at"] is None
    assert len(audit) == 1
    assert audit[0]["action"] == "replace_resume"
    assert audit[0]["subject_type"] == "resume"
    assert outbox[0]["xmin"] == audit[0]["xmin"] == res_xmin, "one transaction"


@pytest.mark.asyncio
async def test_the_audit_details_are_exactly_the_pinned_keys_and_carry_no_filename(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)
    assert resp.status_code == 202

    async with pg_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM audit_log WHERE subject_id = $1", rid)
    assert len(rows) == 1
    assert json.loads(rows[0]["details"]) == {
        "old_sha256": hashlib.sha256(_OLD).hexdigest(),
        "new_sha256": hashlib.sha256(_NEW).hexdigest(),
        "old_size": len(_OLD),
        "new_size": len(_NEW),
        "new_mime": MIME_TXT,
        "cover_replaced": False,
    }
    whole = json.dumps({k: str(v) for k, v in dict(rows[0]).items()}).lower()
    assert "mctestface" not in whole
    assert "filename" not in whole


# ── refusals leave everything exactly as it was ───────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "needle"),
    [
        ("withdrawn", "reinstate"),
        ("uploaded", "already queued or running"),
        ("parsing", "already queued or running"),
        ("same_file", "re-parse"),
        ("dup_in_job", "already uploaded"),
    ],
)
async def test_a_refusal_is_409_and_leaves_row_blobs_outbox_and_audit_untouched(
    pg_pool: asyncpg.Pool,
    store: BlobStore,
    tmp_path: Path,
    scenario: str,
    needle: str,
) -> None:
    job_id = await _insert_job(pg_pool)
    other = await _seed(pg_pool, store, job_id, data=b"another candidate\n")
    data = _NEW
    if scenario == "same_file":
        rid = await _seed(pg_pool, store, job_id, data=_NEW)
    elif scenario == "dup_in_job":
        rid = await _seed(pg_pool, store, job_id)
        data = b"another candidate\n"
    elif scenario == "withdrawn":
        rid = await _seed(pg_pool, store, job_id, withdrawn=True)
    else:
        rid = await _seed(pg_pool, store, job_id, status=scenario)
    before_row = await _row(pg_pool, rid)
    other_before = await _row(pg_pool, other)
    files_before = _files(tmp_path)
    arq = _arq()

    resp = await _post(_build_app(pg_pool, store, arq), rid, data=data)

    assert resp.status_code == 409, resp.text
    assert needle in resp.json()["detail"].lower()
    assert await _row(pg_pool, rid) == before_row
    assert await _row(pg_pool, other) == other_before
    assert _files(tmp_path) == files_before, "no orphan blob, no lost blob"
    assert await _count(pg_pool, "SELECT count(*) FROM outbox") == 0
    assert await _count(pg_pool, "SELECT count(*) FROM audit_log") == 0
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_file_that_differs_from_every_other_resume_is_not_refused(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    """The dedup is against OTHER résumés only, and only on an equal hash."""
    job_id = await _insert_job(pg_pool)
    await _seed(pg_pool, store, job_id, data=b"someone else entirely\n")
    rid = await _seed(pg_pool, store, job_id)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)

    assert resp.status_code == 202


@pytest.mark.asyncio
async def test_the_same_bytes_in_a_different_job_are_not_a_duplicate(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    job_a = await _insert_job(pg_pool)
    job_b = await _insert_job(pg_pool)
    await _seed(pg_pool, store, job_b, data=_NEW)
    rid = await _seed(pg_pool, store, job_a)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)

    assert resp.status_code == 202


@pytest.mark.asyncio
async def test_a_second_replace_while_the_first_is_in_flight_is_409(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    app = _build_app(pg_pool, store, _arq())

    first = await _post(app, rid)
    key_after_first = (await _row(pg_pool, rid))["blob_key"]
    second = await _post(app, rid, data=b"a third version\n")

    assert first.status_code == 202
    assert second.status_code == 409
    assert (await _row(pg_pool, rid))["blob_key"] == key_after_first
    assert _files(tmp_path) == [key_after_first]


@pytest.mark.asyncio
async def test_an_unknown_resume_is_404_and_leaves_no_blob(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    resp = await _post(_build_app(pg_pool, store, _arq()), uuid.uuid4())
    assert resp.status_code == 404
    assert resp.json().get("code") == "resource.not_found"
    assert _files(tmp_path) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("empty.txt", b"", 422),
        ("resume.exe", b"MZ\x90\x00", 422),
        ("bundle.zip", b"PK\x03\x04", 422),
        ("big.txt", b"a" * (10 * 1024 * 1024 + 1), 413),
    ],
)
async def test_an_invalid_file_changes_nothing(
    pg_pool: asyncpg.Pool,
    store: BlobStore,
    tmp_path: Path,
    name: str,
    data: bytes,
    status: int,
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    before = await _row(pg_pool, rid)
    files_before = _files(tmp_path)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid, name=name, data=data)

    assert resp.status_code == status
    assert await _row(pg_pool, rid) == before
    assert _files(tmp_path) == files_before


@pytest.mark.asyncio
async def test_unchecked_consent_changes_nothing(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    before = await _row(pg_pool, rid)
    files_before = _files(tmp_path)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid, consent="false")

    assert resp.status_code == 422
    assert await _row(pg_pool, rid) == before
    assert _files(tmp_path) == files_before


# ── atomicity and the race ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failure_inside_the_transaction_rolls_everything_back_and_cleans_up(
    pg_pool: asyncpg.Pool,
    store: BlobStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, cover_blob=True)
    before = await _row(pg_pool, rid)
    files_before = _files(tmp_path)

    async def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", _boom)
    async with pg_pool.acquire() as conn:
        with pytest.raises(RuntimeError, match="outbox down"):
            await resume_service.replace_resume_file(
                conn,
                store,
                rid,
                file=("new-testy-mctestface.txt", _NEW),
                consent_acknowledged=True,
                cover_letter_file=("cover.txt", _NEW_COVER),
                actor_kind="service",
                actor_user_id=None,
                actor_service="test-actor",
            )

    assert await _row(pg_pool, rid) == before, "the UPDATE must roll back"
    assert await _count(pg_pool, "SELECT count(*) FROM audit_log") == 0
    assert _files(tmp_path) == files_before, "both NEW blobs deleted, olds kept"


@pytest.mark.asyncio
async def test_a_unique_violation_race_is_409_and_leaves_no_new_blob(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    """A concurrent upload of the same bytes is still UNCOMMITTED when the
    replace's dedup SELECT runs, so the SELECT sees nothing; the replace's
    UPDATE then blocks on the unique index and, once the upload commits, fails
    with ``UniqueViolationError``. That must be a 409, not a 500, and the new
    blob must be deleted."""
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    before = await _row(pg_pool, rid)
    files_before = _files(tmp_path)
    arq = _arq()
    app = _build_app(pg_pool, store, arq)

    racer = await pg_pool.acquire()
    tx = racer.transaction()
    await tx.start()
    await racer.execute(
        "INSERT INTO resumes (job_id, blob_key, original_filename, mime_type, "
        "file_size_bytes, sha256, consent_acknowledged) "
        "VALUES ($1, 'resumes/racer.txt', 'racer.txt', $2, $3, $4, TRUE)",
        job_id,
        MIME_TXT,
        len(_NEW),
        hashlib.sha256(_NEW).hexdigest(),
    )
    task = asyncio.create_task(_post(app, rid))
    try:
        async with pg_pool.acquire() as watcher:
            for _ in range(30):
                waiting = await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
                if waiting:
                    break
                await asyncio.sleep(0.1)
    finally:
        await tx.commit()
        await pg_pool.release(racer)
    resp = await task

    assert resp.status_code == 409, resp.text
    assert "already uploaded" in resp.json()["detail"].lower()
    assert await _row(pg_pool, rid) == before
    assert _files(tmp_path) == files_before, "the NEW blob must not be left behind"
    assert await _count(pg_pool, "SELECT count(*) FROM outbox") == 0
    assert await _count(pg_pool, "SELECT count(*) FROM audit_log") == 0
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_enqueue_happens_after_commit_and_after_the_old_blob_is_gone(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    old_key = (await _row(pg_pool, rid))["blob_key"]
    seen: dict[str, Any] = {}

    async def _enqueue(*_a: Any, **_k: Any) -> None:
        # A DIFFERENT connection: it only sees committed data.
        async with pg_pool.acquire() as other:
            seen["status"] = await other.fetchval(
                "SELECT status::text FROM resumes WHERE id = $1", rid
            )
            seen["key"] = await other.fetchval(
                "SELECT blob_key FROM resumes WHERE id = $1", rid
            )
        seen["old_exists"] = (tmp_path / old_key).exists()

    arq = MagicMock(enqueue_job=AsyncMock(side_effect=_enqueue))
    resp = await _post(_build_app(pg_pool, store, arq), rid)

    assert resp.status_code == 202
    assert seen["status"] == "uploaded"
    assert seen["key"] != old_key
    assert seen["old_exists"] is False


# ── the cover letter ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_without_a_new_cover_the_existing_cover_is_kept(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, cover_blob=True)
    before = await _row(pg_pool, rid)

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)

    assert resp.status_code == 202
    after = await _row(pg_pool, rid)
    assert after["cover_letter_blob_key"] == before["cover_letter_blob_key"]
    assert await store.get(after["cover_letter_blob_key"]) == _OLD_COVER
    async with pg_pool.acquire() as conn:
        details = await conn.fetchval(
            "SELECT details::text FROM audit_log WHERE subject_id = $1", rid
        )
    assert json.loads(details)["cover_replaced"] is False


@pytest.mark.asyncio
async def test_a_new_cover_file_replaces_the_old_cover_and_its_blob(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(
        pg_pool, store, job_id, cover_blob=True, cover_text="Dear team, pasted."
    )
    before = await _row(pg_pool, rid)

    resp = await _post(
        _build_app(pg_pool, store, _arq()),
        rid,
        cover_file=("cover.txt", _NEW_COVER, "text/plain"),
    )

    assert resp.status_code == 202, resp.text
    after = await _row(pg_pool, rid)
    new_cover = after["cover_letter_blob_key"]
    assert re.fullmatch(rf"cover_letters/{_UUID}\.txt", new_cover)
    assert new_cover != before["cover_letter_blob_key"]
    assert await store.get(new_cover) == _NEW_COVER
    assert not (tmp_path / before["cover_letter_blob_key"]).exists()
    assert after["cover_letter_text"] is None, "the blob wins over text; clear it"
    assert _files(tmp_path) == sorted([after["blob_key"], new_cover])
    async with pg_pool.acquire() as conn:
        details = await conn.fetchval(
            "SELECT details::text FROM audit_log WHERE subject_id = $1", rid
        )
    assert json.loads(details)["cover_replaced"] is True
    assert "cover.txt" not in details


@pytest.mark.asyncio
async def test_new_cover_text_replaces_the_old_cover_and_deletes_its_blob(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, cover_blob=True)
    before = await _row(pg_pool, rid)

    resp = await _post(
        _build_app(pg_pool, store, _arq()), rid, cover_text="Dear team, a fresh note."
    )

    assert resp.status_code == 202, resp.text
    after = await _row(pg_pool, rid)
    assert after["cover_letter_blob_key"] is None
    assert not (tmp_path / before["cover_letter_blob_key"]).exists()
    async with pg_pool.acquire() as conn:
        plain = await conn.fetchval(
            "SELECT pgp_sym_decrypt(cover_letter_text, $2) FROM resumes WHERE id = $1",
            rid,
            TEST_PII_KEY,
        )
    assert plain == "Dear team, a fresh note."
    assert _files(tmp_path) == [after["blob_key"]]


@pytest.mark.asyncio
async def test_a_cover_file_and_cover_text_together_change_nothing(
    pg_pool: asyncpg.Pool, store: BlobStore, tmp_path: Path
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id, cover_blob=True)
    before = await _row(pg_pool, rid)
    files_before = _files(tmp_path)

    resp = await _post(
        _build_app(pg_pool, store, _arq()),
        rid,
        cover_file=("cover.txt", _NEW_COVER, "text/plain"),
        cover_text="Dear team, both.",
    )

    assert resp.status_code == 422
    assert await _row(pg_pool, rid) == before
    assert _files(tmp_path) == files_before


# ── S2: the out-of-date marker moves ──────────────────────────────────────


@pytest.mark.asyncio
async def test_a_replace_after_a_shortlist_marks_it_out_of_date(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    job_id = await _insert_job(pg_pool)
    rid = await _seed(pg_pool, store, job_id)
    async with pg_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO shortlist_entries
                (job_id, resume_id, rank, score_final, score_breakdown, evidence,
                 pipeline_meta, generated_at)
            VALUES ($1, $2, 1, 0.5, '{}'::jsonb, '[]'::jsonb, '{}'::jsonb,
                    now() - interval '1 hour')
            """,
            job_id,
            rid,
        )
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 0

    resp = await _post(_build_app(pg_pool, store, _arq()), rid)
    assert resp.status_code == 202

    async with pg_pool.acquire() as conn:
        # REVIEW FIX D (deliberate spec change): the replaced row is only
        # queued (status 'uploaded'); it counts once its parse has finished.
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 0
        await conn.execute(
            "UPDATE resumes SET status = 'parsed', parsed = '{\"degraded\": false}', "
            "parsed_at = now() WHERE id = $1",
            rid,
        )
        assert await shortlist_service.count_reparsed_since_ranking(conn, job_id) == 1


# ── review fix A: a cover letter shared by a batch survives one row's Replace ─


@pytest.mark.asyncio
async def test_replacing_one_row_keeps_the_cover_blob_its_sibling_still_uses(
    pg_pool: asyncpg.Pool, store: BlobStore
) -> None:
    """``upload_resumes`` stores ONE cover blob and points every row of a
    multi-résumé batch at it. Replacing a cover on one row must not delete the
    blob while another row still references it (security review F1)."""
    job_id = await _insert_job(pg_pool)
    async with pg_pool.acquire() as conn:
        results = await resume_service.upload_resumes(
            conn,
            store,
            job_id=job_id,
            files=[
                ("first.txt", b"First candidate, backend engineer.\n"),
                ("second.txt", b"Second candidate, data engineer.\n"),
            ],
            consent_acknowledged=True,
            cover_letter_file=("cover.txt", _OLD_COVER),
        )
        assert [r.outcome for r in results] == ["accepted", "accepted"]
        first, second = (r.resume_id for r in results)
        await conn.execute(
            "UPDATE resumes SET status = 'parsed', parsed = '{\"degraded\": false}', "
            "parsed_at = now() WHERE job_id = $1",
            job_id,
        )
    shared = (await _row(pg_pool, first))["cover_letter_blob_key"]
    assert shared is not None
    assert (await _row(pg_pool, second))["cover_letter_blob_key"] == shared

    resp = await _post(
        _build_app(pg_pool, store, _arq()), first, cover_text="A new pasted cover."
    )
    assert resp.status_code == 202, resp.text

    assert (await _row(pg_pool, first))["cover_letter_blob_key"] is None
    assert (await _row(pg_pool, second))["cover_letter_blob_key"] == shared
    assert await store.get(shared) == _OLD_COVER

    # once the LAST referencing row is replaced the blob really is deleted
    resp = await _post(
        _build_app(pg_pool, store, _arq()),
        second,
        data=b"Second candidate, now with a new file.\n",
        cover_text="Another pasted cover.",
    )
    assert resp.status_code == 202, resp.text
    with pytest.raises(BlobNotFound):
        await store.get(shared)
