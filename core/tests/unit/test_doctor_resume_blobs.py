"""RED -- slice S6: doctor warns about résumé / cover-letter blobs no row references.

S5 "Replace" puts the new blob under ``resumes/{id}-{uuid4}.{ext}``, commits, then
best-effort deletes the old blob and the old cover blob. A failed delete leaves
an orphan: bytes of a candidate's file that no row can ever reach or retire.

API pinned (``src/doctor.py``)::

    run_checks(..., blob_store=<BlobStore | None>)   # None => check skipped
    _RESUME_BLOB_PREFIXES == ("resumes/", "cover_letters/")
    _RESUME_BLOB_REFS_SQL   reads resumes.blob_key and resumes.cover_letter_blob_key
                            with NO withdrawn / status filter, through conn.fetch
    Finding(check="pg.resume_blobs_orphaned", severity="warn",
            count=<orphan keys>, detail=<count + at most 3 example keys>,
            remedy=<non-empty>)

The listing mirrors ``sweep_orphan_blobs``: ``BlobStore.list_keys(prefix)`` and a
grace window via ``age_seconds`` so a blob S5 has put but not yet committed is
never flagged. A warn never fails the run (``exit_code`` stays 0).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src import doctor

_CHECK = "pg.resume_blobs_orphaned"
_OLD = 7 * 24 * 3600.0
_YOUNG = 5.0


def _acm(value: Any) -> Any:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=value)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _pg(
    refs: list[dict[str, Any]] | None = None, *, raises: Exception | None = None
) -> MagicMock:
    """The five legacy fetchval answers (all clean) + a SQL-dispatched fetch."""
    conn = MagicMock(name="pg")
    conn.fetchval = AsyncMock(side_effect=[0, 0, 0, 0, 0])

    async def _fetch(sql: str, *_a: Any) -> list[dict[str, Any]]:
        if "FROM resumes" in sql:
            if raises is not None:
                raise raises
            return refs or []
        return []

    conn.fetch = AsyncMock(side_effect=_fetch)
    pool = MagicMock(name="pool")
    pool.acquire = MagicMock(return_value=_acm(conn))
    return pool


def _neo() -> MagicMock:
    session = MagicMock(name="session")

    async def _run(*_a: Any, **_k: Any) -> Any:
        result = MagicMock()
        result.single = AsyncMock(return_value={"n": 0})
        return result

    session.run = AsyncMock(side_effect=_run)
    driver = MagicMock(name="driver")
    driver.session = MagicMock(return_value=_acm(session))
    return driver


def _store(keys: list[str], ages: dict[str, float] | None = None) -> MagicMock:
    """A BlobStore fake: list_keys filters by prefix; age defaults to old."""
    store = MagicMock(name="store")

    async def _list(prefix: str = "") -> list[str]:
        return sorted(k for k in keys if k.startswith(prefix))

    async def _age(key: str) -> float | None:
        return (ages or {}).get(key, _OLD)

    store.list_keys = AsyncMock(side_effect=_list)
    store.age_seconds = AsyncMock(side_effect=_age)
    return store


def _ref(blob: str, cover: str | None = None) -> dict[str, Any]:
    return {"blob_key": blob, "cover_letter_blob_key": cover}


def _rk() -> str:
    return f"resumes/{uuid4()}.pdf"


def _ck() -> str:
    return f"cover_letters/{uuid4()}.pdf"


async def _run(pg: Any, store: Any) -> list[doctor.Finding]:
    return await doctor.run_checks(pg=pg, neo4j=_neo(), blob_store=store)


def _mine(findings: list[doctor.Finding]) -> list[doctor.Finding]:
    return [f for f in findings if f.check == _CHECK]


@pytest.mark.asyncio
async def test_every_blob_referenced_means_no_finding() -> None:
    r, c = _rk(), _ck()
    findings = await _run(_pg([_ref(r, c)]), _store([r, c]))
    assert not _mine(findings)
    assert not [f for f in findings if f.check.endswith(".unreachable")], findings


@pytest.mark.asyncio
async def test_an_empty_store_means_no_finding() -> None:
    assert not _mine(await _run(_pg([]), _store([])))


@pytest.mark.asyncio
async def test_an_orphan_resume_blob_warns_with_a_count_and_never_fails() -> None:
    kept, orphan1, orphan2 = _rk(), _rk(), _rk()
    findings = await _run(_pg([_ref(kept)]), _store([kept, orphan1, orphan2]))
    (f,) = _mine(findings)
    assert f.severity == "warn"
    assert f.count == 2
    assert "2" in f.detail
    assert f.remedy.strip()
    assert doctor.exit_code(findings) == 0


@pytest.mark.asyncio
async def test_an_orphan_cover_letter_blob_warns() -> None:
    r, orphan = _rk(), _ck()
    findings = await _run(_pg([_ref(r)]), _store([r, orphan]))
    (f,) = _mine(findings)
    assert f.severity == "warn"
    assert f.count == 1


@pytest.mark.asyncio
async def test_a_cover_key_is_judged_against_the_cover_column() -> None:
    """A cover blob referenced by cover_letter_blob_key is not an orphan, and a
    resume row with no cover does not make a cover blob look referenced."""
    r, cover = _rk(), _ck()
    assert not _mine(await _run(_pg([_ref(r, cover)]), _store([r, cover])))
    assert _mine(await _run(_pg([_ref(r, None)]), _store([r, cover])))


@pytest.mark.asyncio
async def test_orphans_in_both_prefixes_are_counted_together() -> None:
    findings = await _run(_pg([]), _store([_rk(), _ck()]))
    (f,) = _mine(findings)
    assert f.count == 2


@pytest.mark.asyncio
async def test_a_blob_inside_the_grace_window_is_not_flagged() -> None:
    """S5 puts the blob BEFORE its transaction commits."""
    fresh, stale = _rk(), _rk()
    findings = await _run(_pg([]), _store([fresh, stale], {fresh: _YOUNG}))
    (f,) = _mine(findings)
    assert f.count == 1
    assert fresh not in f.detail
    assert stale in f.detail


@pytest.mark.asyncio
async def test_a_blob_that_vanished_between_list_and_age_is_not_flagged() -> None:
    gone = _rk()
    store = _store([gone])
    store.age_seconds = AsyncMock(return_value=None)
    assert not _mine(await _run(_pg([]), store))


@pytest.mark.asyncio
async def test_detail_names_at_most_three_example_keys() -> None:
    orphans = [_rk() for _ in range(6)]
    (f,) = _mine(await _run(_pg([]), _store(orphans)))
    assert f.count == 6
    assert sum(k in f.detail for k in orphans) == 3


@pytest.mark.asyncio
async def test_without_a_blob_store_the_check_is_skipped_not_failed() -> None:
    findings = await doctor.run_checks(pg=_pg([]), neo4j=_neo())
    assert not _mine(findings)
    assert not [f for f in findings if f.check.endswith(".unreachable")], findings


@pytest.mark.asyncio
async def test_a_failing_listing_becomes_a_finding_not_a_traceback() -> None:
    store = _store([])
    store.list_keys = AsyncMock(side_effect=OSError("disk gone"))
    findings = await _run(_pg([]), store)
    assert any(f.severity == "fail" and "disk gone" in f.detail for f in findings)
    assert doctor.exit_code(findings) == 1


def test_the_prefixes_and_sql_cover_both_columns_with_no_status_filter() -> None:
    assert doctor._RESUME_BLOB_PREFIXES == ("resumes/", "cover_letters/")
    sql = doctor._RESUME_BLOB_REFS_SQL.lower()
    assert "blob_key" in sql
    assert "cover_letter_blob_key" in sql
    assert "withdrawn" not in sql
    assert "status" not in sql
    assert "count(" not in sql
