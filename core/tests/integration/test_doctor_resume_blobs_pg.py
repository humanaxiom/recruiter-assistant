"""RED -- slice S6, integration half: the doctor's orphan-blob check against a
REAL Postgres and a REAL filesystem ``BlobStore``.

The unit tests prove the logic against fakes. Only a real database proves the
reference SQL reads the real ``resumes`` columns, and that a WITHDRAWN row (which
keeps its blob) is not mistaken for an orphan.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from testcontainers.postgres import PostgresContainer

from src import doctor
from src.models.ddl import init_schema
from src.storage.blob_store import BlobStore

_CHECK = "pg.resume_blobs_orphaned"


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine") as pg:
        yield re.sub(r"\+\w+", "", pg.get_connection_url(), count=1)


@pytest.fixture
async def pg_pool(pg_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=2, max_size=4)
    await init_schema(pool)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE jobs, resumes, outbox CASCADE")
    try:
        yield pool
    finally:
        await pool.close()


def _neo() -> MagicMock:
    session = MagicMock(name="session")

    async def _run(*_a: Any, **_k: Any) -> Any:
        result = MagicMock()
        result.single = AsyncMock(return_value={"n": 0})
        return result

    session.run = AsyncMock(side_effect=_run)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    driver = MagicMock(name="driver")
    driver.session = MagicMock(return_value=cm)
    return driver


async def _job(pool: asyncpg.Pool) -> uuid.UUID:
    async with pool.acquire() as conn:
        jid: uuid.UUID = await conn.fetchval(
            "INSERT INTO jobs (title, description_raw) VALUES ('t', 'raw') RETURNING id"
        )
    return jid


async def _resume(
    pool: asyncpg.Pool,
    job_id: uuid.UUID,
    blob_key: str,
    cover_key: str | None = None,
    *,
    withdrawn: bool = False,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO resumes (
                job_id, blob_key, original_filename, mime_type, file_size_bytes,
                sha256, consent_acknowledged, status, cover_letter_blob_key,
                withdrawn_at
            ) VALUES ($1, $2, 'r.pdf', 'application/pdf', 10, $3, TRUE, 'parsed',
                      $4, CASE WHEN $5::boolean THEN now() ELSE NULL END)
            """,
            job_id,
            blob_key,
            uuid.uuid4().hex,
            cover_key,
            withdrawn,
        )


async def _put(store: BlobStore, key: str, *, age_s: float = 7200.0) -> str:
    await store.put(key, b"x", content_type="application/pdf")
    old = time.time() - age_s
    os.utime(store._resolve(key), (old, old))
    return key


def _rk() -> str:
    return f"resumes/{uuid.uuid4()}.pdf"


def _ck() -> str:
    return f"cover_letters/{uuid.uuid4()}.pdf"


@pytest.mark.asyncio
async def test_referenced_blobs_including_a_withdrawn_rows_are_not_orphans(
    pg_pool: asyncpg.Pool, tmp_path: Path
) -> None:
    store = BlobStore(str(tmp_path))
    job = await _job(pg_pool)
    live, live_cover = await _put(store, _rk()), await _put(store, _ck())
    gone = await _put(store, _rk())
    await _resume(pg_pool, job, live, live_cover)
    await _resume(pg_pool, job, gone, withdrawn=True)

    findings = await doctor.run_checks(pg=pg_pool, neo4j=_neo(), blob_store=store)
    assert not [f for f in findings if f.check == _CHECK]
    assert not [f for f in findings if f.check.endswith(".unreachable")], findings


@pytest.mark.asyncio
async def test_unreferenced_resume_and_cover_blobs_warn_and_exit_zero(
    pg_pool: asyncpg.Pool, tmp_path: Path
) -> None:
    store = BlobStore(str(tmp_path))
    job = await _job(pg_pool)
    live = await _put(store, _rk())
    await _resume(pg_pool, job, live)
    await _put(store, _rk())  # replaced-away résumé blob whose delete failed
    await _put(store, _ck())  # replaced-away cover blob whose delete failed
    await _put(store, "resume_exports/not-ours.zip")  # other prefix: ignored

    findings = await doctor.run_checks(pg=pg_pool, neo4j=_neo(), blob_store=store)
    (f,) = [x for x in findings if x.check == _CHECK]
    assert f.severity == "warn"
    assert f.count == 2
    assert doctor.exit_code(findings) == 0


@pytest.mark.asyncio
async def test_a_blob_written_moments_ago_is_inside_the_grace_window(
    pg_pool: asyncpg.Pool, tmp_path: Path
) -> None:
    store = BlobStore(str(tmp_path))
    await _put(store, _rk(), age_s=1.0)  # put, transaction not yet committed

    findings = await doctor.run_checks(pg=pg_pool, neo4j=_neo(), blob_store=store)
    assert not [f for f in findings if f.check == _CHECK]


@pytest.mark.asyncio
async def test_a_cover_blob_shared_by_two_rows_is_not_an_orphan(
    pg_pool: asyncpg.Pool, tmp_path: Path
) -> None:
    """``upload_resumes`` points every row of a batch at ONE cover blob."""
    store = BlobStore(str(tmp_path))
    job = await _job(pg_pool)
    shared = await _put(store, _ck())
    await _resume(pg_pool, job, await _put(store, _rk()), shared)
    await _resume(pg_pool, job, await _put(store, _rk()), shared)

    findings = await doctor.run_checks(pg=pg_pool, neo4j=_neo(), blob_store=store)
    assert not [f for f in findings if f.check == _CHECK]
