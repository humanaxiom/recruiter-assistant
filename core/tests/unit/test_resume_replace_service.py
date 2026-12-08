"""RED — ``resume_service.replace_resume_file`` (S5), the service contract.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md section 3). Pinned order
of work, each step observable here through a scripted connection and a recording
blob store (real Postgres behaviour is pinned in
``tests/integration/test_resume_replace_pg.py``):

1. validate (consent, cover rules, empty / oversize / mime / zip, combined
   export) -- before ANY I/O;
2. ``blob_store.put`` of the new file under a NEW key
   ``resumes/{id}-{uuid4}.{ext}`` (never the old key);
3. one transaction: ``SELECT ... FOR UPDATE``; refuse withdrawn / in-flight /
   same-file / duplicate-in-job; UPDATE; ``audit_service.record_audit``
   (``replace_resume``, NO filename); ``outbox_service.enqueue_outbox``
   (``resume.unprojected``);
4. commit;
5. best-effort delete of the OLD blob (and the old cover blob when the cover
   was replaced);
6. on ANY failure after step 2, delete the NEW blob(s) and re-raise.

The scripted connection answers by SQL shape: a ``SELECT ... FOR UPDATE``
returns the résumé row (keyed by the real ``resumes`` column names), any other
``SELECT`` is the duplicate lookup, anything else is the write.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest

from src.errors import ConflictError, FileRejectedError, NotFoundError
from src.services import combined_export, resume_service

_OLD_NAME = "old-testy-mctestface.txt"
_NEW_NAME = "new-testy-mctestface.txt"
_OLD_BYTES = b"Testy McTestface, the old file.\n"
_NEW_BYTES = b"Testy McTestface, the NEW file with more years.\n"
_FOR_UPDATE = re.compile(r"\bFOR\s+(NO\s+KEY\s+)?UPDATE\b", re.IGNORECASE)
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"

_ACTOR: dict[str, Any] = {
    "actor_kind": "service",
    "actor_user_id": None,
    "actor_service": "test-actor",
}


class _Txn:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def __aenter__(self) -> None:
        self._events.append("txn:begin")

    async def __aexit__(self, et: Any, ev: Any, tb: Any) -> bool:
        self._events.append("txn:commit" if et is None else "txn:rollback")
        return False


class _FakeConn:
    def __init__(
        self,
        events: list[str],
        *,
        row: dict[str, Any] | None,
        dup: UUID | None = None,
        write_error: Exception | None = None,
    ) -> None:
        self.events = events
        self.row = row
        self.dup = dup
        self.write_error = write_error
        self.write_sql: list[str] = []

    def transaction(self) -> _Txn:
        return _Txn(self.events)

    def _answer(self, sql: str) -> Any:
        if _FOR_UPDATE.search(sql):
            return self.row
        if sql.lstrip().upper().startswith("SELECT"):
            return self.dup
        self.write_sql.append(sql)
        if self.write_error is not None:
            raise self.write_error
        return {"id": self.row["id"] if self.row else None}

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return self._answer(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return self._answer(sql)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        got = self._answer(sql)
        return [] if got is None else [got]

    async def execute(self, sql: str, *args: Any) -> str:
        self._answer(sql)
        return "UPDATE 1"


class _Blobs:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.puts: list[str] = []
        self.deletes: list[str] = []

    async def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.puts.append(key)
        self.events.append(f"put:{key}")

    async def delete(self, key: str) -> None:
        self.deletes.append(key)
        self.events.append(f"delete:{key}")


def _row(
    resume_id: UUID,
    *,
    status: str = "parsed",
    withdrawn: bool = False,
    sha256: str | None = None,
    cover_key: str | None = None,
) -> dict[str, Any]:
    return {
        "id": resume_id,
        "job_id": uuid4(),
        "status": status,
        "withdrawn_at": dt.datetime(2026, 12, 1, tzinfo=dt.UTC) if withdrawn else None,
        "blob_key": f"resumes/{resume_id}.txt",
        "original_filename": _OLD_NAME,
        "mime_type": "text/plain",
        "file_size_bytes": len(_OLD_BYTES),
        "sha256": sha256 or hashlib.sha256(_OLD_BYTES).hexdigest(),
        "cover_letter_blob_key": cover_key,
    }


class _Spies:
    def __init__(self, events: list[str]) -> None:
        self.audit: list[dict[str, Any]] = []
        self.outbox: list[dict[str, Any]] = []
        self.events = events


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def spies(events: list[str], monkeypatch: pytest.MonkeyPatch) -> _Spies:
    s = _Spies(events)

    async def _audit(conn: Any, **kw: Any) -> None:
        s.audit.append(kw)
        events.append("audit")

    async def _outbox(conn: Any, **kw: Any) -> None:
        s.outbox.append(kw)
        events.append("outbox")

    monkeypatch.setattr(resume_service.audit_service, "record_audit", _audit)
    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", _outbox)
    return s


async def _replace(
    conn: _FakeConn,
    blobs: _Blobs,
    resume_id: UUID,
    *,
    name: str = _NEW_NAME,
    data: bytes = _NEW_BYTES,
    consent: bool = True,
    cover_file: tuple[str, bytes] | None = None,
    cover_text: str | None = None,
) -> None:
    await resume_service.replace_resume_file(
        conn,  # type: ignore[arg-type]
        blobs,  # type: ignore[arg-type]
        resume_id,
        file=(name, data),
        consent_acknowledged=consent,
        cover_letter_file=cover_file,
        cover_letter_text=cover_text,
        **_ACTOR,
    )


# ── happy path: order of work ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_new_blob_key_is_fresh_and_never_the_old_one(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid))
    blobs = _Blobs(events)
    await _replace(conn, blobs, rid)
    assert len(blobs.puts) == 1
    key = blobs.puts[0]
    assert key != f"resumes/{rid}.txt"
    assert re.fullmatch(rf"resumes/{rid}-{_UUID}\.txt", key), key


@pytest.mark.asyncio
async def test_two_replaces_never_mint_the_same_key(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    blobs = _Blobs(events)
    await _replace(_FakeConn(events, row=_row(rid)), blobs, rid)
    await _replace(_FakeConn(events, row=_row(rid)), blobs, rid)
    assert blobs.puts[0] != blobs.puts[1]


@pytest.mark.asyncio
async def test_the_blob_is_written_before_the_transaction_and_the_old_one_after_commit(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid))
    blobs = _Blobs(events)
    await _replace(conn, blobs, rid)

    assert events[0].startswith("put:resumes/")
    begin = events.index("txn:begin")
    commit = events.index("txn:commit")
    # audit + outbox ride the SAME transaction as the UPDATE
    assert begin < events.index("audit") < commit
    assert begin < events.index("outbox") < commit
    # the old blob is deleted only once the swap is durable
    old_delete = events.index(f"delete:resumes/{rid}.txt")
    assert old_delete > commit
    assert blobs.deletes == [f"resumes/{rid}.txt"]


@pytest.mark.asyncio
async def test_the_new_blob_is_never_deleted_on_success(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    blobs = _Blobs(events)
    await _replace(_FakeConn(events, row=_row(rid)), blobs, rid)
    assert blobs.puts[0] not in blobs.deletes


@pytest.mark.asyncio
async def test_the_row_is_actually_written(events: list[str], spies: _Spies) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid))
    await _replace(conn, _Blobs(events), rid)
    assert any("UPDATE" in s.upper() and "resumes" in s.lower() for s in conn.write_sql)


# ── audit + outbox ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_one_replace_resume_audit_row_with_exactly_the_pinned_details(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    await _replace(_FakeConn(events, row=_row(rid)), _Blobs(events), rid)
    assert len(spies.audit) == 1
    call = spies.audit[0]
    assert call["action"] == "replace_resume"
    assert call["subject_type"] == "resume"
    assert call["subject_id"] == rid
    assert call["actor_kind"] == "service"
    assert call["actor_service"] == "test-actor"
    assert call["details"] == {
        "old_sha256": hashlib.sha256(_OLD_BYTES).hexdigest(),
        "new_sha256": hashlib.sha256(_NEW_BYTES).hexdigest(),
        "old_size": len(_OLD_BYTES),
        "new_size": len(_NEW_BYTES),
        "new_mime": "text/plain",
        "cover_replaced": False,
    }


@pytest.mark.asyncio
async def test_the_audit_call_carries_no_filename_anywhere(
    events: list[str], spies: _Spies
) -> None:
    """A filename is very often the candidate's name. Neither the old nor the
    new one, nor any filename-shaped key, may reach ``audit_log``."""
    rid = uuid4()
    await _replace(_FakeConn(events, row=_row(rid)), _Blobs(events), rid)
    blob = json.dumps(spies.audit, default=str).lower()
    assert "filename" not in blob
    assert _OLD_NAME.lower() not in blob
    assert _NEW_NAME.lower() not in blob
    assert "mctestface" not in blob
    assert "original_filename" not in json.dumps(spies.audit[0].get("details"))


@pytest.mark.asyncio
async def test_one_unprojected_outbox_row_with_an_empty_payload(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    await _replace(_FakeConn(events, row=_row(rid)), _Blobs(events), rid)
    assert len(spies.outbox) == 1
    call = spies.outbox[0]
    assert call["aggregate"] == "resume"
    assert call["aggregate_id"] == rid
    assert call["event_type"] == "resume.unprojected"
    assert call["payload"] == {}


# ── the cover letter ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_without_a_new_cover_the_old_one_is_kept(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid, cover_key="cover_letters/old.txt"))
    blobs = _Blobs(events)
    await _replace(conn, blobs, rid)
    assert len(blobs.puts) == 1
    assert "cover_letters/old.txt" not in blobs.deletes
    assert spies.audit[0]["details"]["cover_replaced"] is False


@pytest.mark.asyncio
async def test_a_new_cover_file_gets_a_server_key_and_the_old_one_goes_after_commit(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid, cover_key="cover_letters/old.txt"))
    blobs = _Blobs(events)
    await _replace(conn, blobs, rid, cover_file=("cover.txt", b"Dear team,\n"))

    covers = [k for k in blobs.puts if k.startswith("cover_letters/")]
    assert len(covers) == 1
    assert re.fullmatch(rf"cover_letters/{_UUID}\.txt", covers[0]), covers[0]
    assert covers[0] != "cover_letters/old.txt"
    assert events.index("delete:cover_letters/old.txt") > events.index("txn:commit")
    assert spies.audit[0]["details"]["cover_replaced"] is True
    assert "cover.txt" not in json.dumps(spies.audit, default=str)


@pytest.mark.asyncio
async def test_a_cover_file_with_no_previous_cover_deletes_nothing_extra(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    blobs = _Blobs(events)
    await _replace(
        _FakeConn(events, row=_row(rid, cover_key=None)),
        blobs,
        rid,
        cover_file=("cover.txt", b"Dear team,\n"),
    )
    assert blobs.deletes == [f"resumes/{rid}.txt"]
    assert spies.audit[0]["details"]["cover_replaced"] is True


# ── refusals: each one cleans up the NEW blob and writes nothing ──────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row_kwargs", "needle"),
    [
        ({"withdrawn": True}, "reinstate"),
        ({"withdrawn": True, "status": "failed"}, "reinstate"),
        ({"status": "uploaded"}, "already queued or running"),
        ({"status": "parsing"}, "already queued or running"),
        (
            {"sha256": hashlib.sha256(_NEW_BYTES).hexdigest()},
            "re-parse",
        ),
    ],
)
async def test_a_refused_state_is_a_409_with_a_plain_reason_and_the_new_blob_is_deleted(
    events: list[str], spies: _Spies, row_kwargs: dict[str, Any], needle: str
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid, **row_kwargs))
    blobs = _Blobs(events)
    with pytest.raises(ConflictError) as exc:
        await _replace(conn, blobs, rid)
    assert needle in exc.value.message.lower()
    assert len(blobs.puts) == 1
    assert blobs.deletes == blobs.puts, "only the NEW blob may be deleted"
    assert f"resumes/{rid}.txt" not in blobs.deletes
    assert conn.write_sql == []
    assert spies.audit == []
    assert spies.outbox == []


@pytest.mark.asyncio
async def test_a_duplicate_of_another_resume_in_the_job_is_409_already_uploaded(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    conn = _FakeConn(events, row=_row(rid), dup=uuid4())
    blobs = _Blobs(events)
    with pytest.raises(ConflictError) as exc:
        await _replace(conn, blobs, rid)
    assert "already uploaded" in exc.value.message.lower()
    assert blobs.deletes == blobs.puts
    assert conn.write_sql == []
    assert spies.audit == [] and spies.outbox == []


@pytest.mark.asyncio
async def test_a_unique_violation_on_the_update_is_409_and_the_new_blob_is_deleted(
    events: list[str], spies: _Spies
) -> None:
    """The dedup SELECT can lose a race with a concurrent upload; the
    ``UNIQUE (job_id, sha256)`` constraint then fires on the UPDATE."""
    rid = uuid4()
    conn = _FakeConn(
        events,
        row=_row(rid),
        write_error=asyncpg.UniqueViolationError("duplicate key"),
    )
    blobs = _Blobs(events)
    with pytest.raises(ConflictError) as exc:
        await _replace(conn, blobs, rid)
    assert "already uploaded" in exc.value.message.lower()
    assert blobs.deletes == blobs.puts
    assert "txn:rollback" in events
    assert spies.audit == [] and spies.outbox == []


@pytest.mark.asyncio
async def test_a_missing_resume_is_not_found_and_the_new_blob_is_deleted(
    events: list[str], spies: _Spies
) -> None:
    rid = uuid4()
    blobs = _Blobs(events)
    with pytest.raises(NotFoundError):
        await _replace(_FakeConn(events, row=None), blobs, rid)
    assert blobs.deletes == blobs.puts


@pytest.mark.asyncio
async def test_any_failure_in_the_transaction_deletes_the_new_blobs_and_reraises(
    events: list[str], spies: _Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    conn = _FakeConn(
        events, row=_row(rid, cover_key="cover_letters/old.txt"), write_error=None
    )

    async def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", _boom)
    blobs = _Blobs(events)
    with pytest.raises(RuntimeError, match="outbox down"):
        await _replace(conn, blobs, rid, cover_file=("cover.txt", b"Dear team,\n"))

    assert len(blobs.puts) == 2  # resume + cover
    assert sorted(blobs.deletes) == sorted(blobs.puts)
    assert f"resumes/{rid}.txt" not in blobs.deletes
    assert "cover_letters/old.txt" not in blobs.deletes
    assert "txn:rollback" in events


@pytest.mark.asyncio
async def test_a_failed_old_blob_delete_does_not_fail_the_replace(
    events: list[str], spies: _Spies
) -> None:
    """Best-effort: the swap is already committed; a blob-store hiccup on the
    OLD key must not turn a durable replace into a 500 (the orphan is the
    doctor's job, S6)."""
    rid = uuid4()

    class _FlakyBlobs(_Blobs):
        async def delete(self, key: str) -> None:
            raise OSError("disk hiccup")

    await _replace(_FakeConn(events, row=_row(rid)), _FlakyBlobs(events), rid)
    assert "txn:commit" in events


# ── validation: before any I/O ────────────────────────────────────────────


def _assert_no_io(events: list[str], blobs: _Blobs, conn: _FakeConn) -> None:
    assert events == []
    assert blobs.puts == [] and blobs.deletes == []
    assert conn.write_sql == []


@pytest.mark.asyncio
async def test_consent_false_raises_before_any_io(events: list[str]) -> None:
    rid = uuid4()
    conn, blobs = _FakeConn(events, row=_row(rid)), _Blobs(events)
    with pytest.raises(ValueError, match="consent"):
        await _replace(conn, blobs, rid, consent=False)
    _assert_no_io(events, blobs, conn)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("empty.txt", b""),
        ("resume.exe", b"MZ\x90\x00"),
        ("resume.pdf", b"PK\x03\x04 docx bytes"),
        ("bundle.zip", b"PK\x03\x04"),
    ],
)
async def test_an_invalid_file_raises_value_error_before_any_io(
    events: list[str], name: str, data: bytes
) -> None:
    rid = uuid4()
    conn, blobs = _FakeConn(events, row=_row(rid)), _Blobs(events)
    with pytest.raises(ValueError):
        await _replace(conn, blobs, rid, name=name, data=data)
    _assert_no_io(events, blobs, conn)


@pytest.mark.asyncio
async def test_an_oversize_file_raises_file_rejected_before_any_io(
    events: list[str],
) -> None:
    rid = uuid4()
    conn, blobs = _FakeConn(events, row=_row(rid)), _Blobs(events)
    with pytest.raises(FileRejectedError):
        await _replace(
            conn, blobs, rid, name="big.txt", data=b"a" * (10 * 1024 * 1024 + 1)
        )
    _assert_no_io(events, blobs, conn)


@pytest.mark.asyncio
async def test_both_cover_sources_raise_before_any_io(events: list[str]) -> None:
    rid = uuid4()
    conn, blobs = _FakeConn(events, row=_row(rid)), _Blobs(events)
    with pytest.raises(ValueError):
        await _replace(
            conn,
            blobs,
            rid,
            cover_file=("cover.txt", b"Dear team,\n"),
            cover_text="Dear team, hello.",
        )
    _assert_no_io(events, blobs, conn)


@pytest.mark.asyncio
async def test_a_combined_export_pdf_raises_before_any_io(
    events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        combined_export, "looks_like_combined_export", lambda *_a, **_k: "combined"
    )
    rid = uuid4()
    conn, blobs = _FakeConn(events, row=_row(rid)), _Blobs(events)
    with pytest.raises(ValueError, match="combined"):
        await _replace(
            conn, blobs, rid, name="export.pdf", data=b"%PDF-1.4\nfake combined\n"
        )
    _assert_no_io(events, blobs, conn)
