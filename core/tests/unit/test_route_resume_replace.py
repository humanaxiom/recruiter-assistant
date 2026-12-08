"""RED — ``POST /resumes/{resume_id}/replace`` (S5), the route contract.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md section 3, last row): a
writer can swap a résumé's FILE and keep the record (consent, uploader, work
authorization, internal flags, shortlist/decision/interview rows). The route is
multipart: ``file`` (required), ``consent_acknowledged`` (the upload route's
``strip().lower() == "true"`` rule), and at most one of ``cover_letter_file`` /
``cover_letter_text``. Writers only (``_RESUME_WRITERS`` +
``require_session_role``). 202 with ``ResumeReparseOut`` (``{id, status:
"queued"}``); ``parse_resume`` is enqueued AFTER the service has committed.

Pinned interface (the coder implements exactly this)::

    resume_service.replace_resume_file(
        conn, blob_store, resume_id, *,
        file: tuple[str, bytes],
        consent_acknowledged: bool,
        cover_letter_file: tuple[str, bytes] | None = None,
        cover_letter_text: str | None = None,
        actor_kind: str, actor_user_id: UUID | None, actor_service: str | None,
    ) -> None

Errors: ``ValueError`` for every validation refusal (route -> 422, as the upload
route maps its ValueError), ``FileRejectedError`` for an oversize file (413),
``ConflictError`` (409) for state refusals, ``NotFoundError`` (404).

Two halves. Tests that monkeypatch ``resume_service.replace_resume_file`` pin the
ROUTE (roles, argument mapping, enqueue, error mapping). Tests that run the REAL
service against a mock connection pin VALIDATION: a refused file must leave the
connection, the blob store and the queue completely untouched.
"""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from src.api.deps import (
    _DEV_ADMIN_SENTINEL_ID,
    Role,
    get_arq,
    resolve_role,
    resolve_user,
)
from src.api.routes import resumes as resumes_routes
from src.errors import AppError, ConflictError, NotFoundError
from src.models.pool import get_db
from src.schemas.auth import User
from src.services import combined_export
from src.storage.blob_store import get_blob_store

_NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)
_NON_WRITER_ROLES: tuple[Role, ...] = (Role.HIRING_MANAGER, Role.AUDITOR)
_GOOD = b"Testy McTestface\nBackend engineer, ten years.\n"
_MAX = 10 * 1024 * 1024


def _mock_conn() -> MagicMock:
    conn = MagicMock(name="conn")
    conn.execute = AsyncMock(return_value="UPDATE 1")
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetchrow = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[])
    conn.transaction = MagicMock(name="transaction")
    return conn


def _mock_store() -> MagicMock:
    return MagicMock(name="blob_store", put=AsyncMock(), delete=AsyncMock())


def _build_app(
    conn: MagicMock,
    *,
    store: MagicMock | None = None,
    arq: MagicMock | None = None,
    role: Role = Role.ADMIN,
) -> FastAPI:
    app = FastAPI()
    app.include_router(resumes_routes.router)

    async def _get_db_override() -> AsyncIterator[Any]:
        yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[get_blob_store] = lambda: store or _mock_store()
    app.dependency_overrides[get_arq] = lambda: arq or MagicMock(
        enqueue_job=AsyncMock()
    )
    app.dependency_overrides[resolve_role] = lambda: role

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _post(
    client: AsyncClient,
    resume_id: UUID,
    *,
    file: tuple[str, bytes, str] | None = ("new-cv.txt", _GOOD, "text/plain"),
    consent: str | None = "true",
    cover_file: tuple[str, bytes, str] | None = None,
    cover_text: str | None = None,
) -> Any:
    files: dict[str, tuple[str, bytes, str]] = {}
    if file is not None:
        files["file"] = file
    if cover_file is not None:
        files["cover_letter_file"] = cover_file
    data: dict[str, str] = {}
    if consent is not None:
        data["consent_acknowledged"] = consent
    if cover_text is not None:
        data["cover_letter_text"] = cover_text
    return await client.post(
        f"/resumes/{resume_id}/replace", files=files or None, data=data
    )


def _assert_untouched(conn: MagicMock, store: MagicMock, arq: MagicMock) -> None:
    conn.transaction.assert_not_called()
    conn.fetchrow.assert_not_awaited()
    conn.fetchval.assert_not_awaited()
    conn.fetch.assert_not_awaited()
    conn.execute.assert_not_awaited()
    store.put.assert_not_awaited()
    store.delete.assert_not_awaited()
    arq.enqueue_job.assert_not_awaited()


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", "hello")
    return buf.getvalue()


# ── 202: the happy path ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_replace_returns_202_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    resume_id = uuid4()
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn())
    async with _client(app) as client:
        resp = await _post(client, resume_id)
    assert resp.status_code == 202
    assert resp.json() == {"id": str(resume_id), "status": "queued"}


@pytest.mark.asyncio
async def test_replace_enqueues_parse_resume_once_with_no_custom_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_id = uuid4()
    monkeypatch.setattr(
        resumes_routes.resume_service, "replace_resume_file", AsyncMock()
    )
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(_mock_conn(), arq=arq)
    async with _client(app) as client:
        resp = await _post(client, resume_id)
    assert resp.status_code == 202
    arq.enqueue_job.assert_awaited_once_with("parse_resume", str(resume_id))
    assert arq.enqueue_job.await_args.kwargs == {}


@pytest.mark.asyncio
async def test_the_service_commits_before_the_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The service owns the transaction, so "after the service returned" IS
    "after commit". Enqueueing first would let a fast worker parse the OLD row."""
    order: list[str] = []

    async def _svc(*_a: Any, **_k: Any) -> None:
        order.append("service")

    async def _enqueue(*_a: Any, **_k: Any) -> None:
        order.append("enqueue")

    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", _svc)
    app = _build_app(_mock_conn(), arq=MagicMock(enqueue_job=_enqueue))
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == 202
    assert order == ["service", "enqueue"]


@pytest.mark.asyncio
async def test_the_service_receives_the_file_the_store_and_the_resume_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_id = uuid4()
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    conn = _mock_conn()
    store = _mock_store()
    app = _build_app(conn, store=store)
    async with _client(app) as client:
        resp = await _post(client, resume_id, file=("new-cv.txt", _GOOD, "text/plain"))
    assert resp.status_code == 202
    svc.assert_awaited_once()
    args = svc.await_args.args
    assert args[0] is conn
    assert args[1] is store
    assert args[2] == resume_id
    kwargs = svc.await_args.kwargs
    assert kwargs["file"] == ("new-cv.txt", _GOOD)
    assert kwargs["consent_acknowledged"] is True
    assert kwargs["cover_letter_file"] is None
    assert kwargs["cover_letter_text"] is None


@pytest.mark.asyncio
async def test_a_cover_file_and_cover_text_are_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn())
    async with _client(app) as client:
        r1 = await _post(
            client, uuid4(), cover_file=("cover.txt", b"Dear team,\n", "text/plain")
        )
        r2 = await _post(client, uuid4(), cover_text="Dear team, hello.")
    assert r1.status_code == 202
    assert r2.status_code == 202
    assert svc.await_args_list[0].kwargs["cover_letter_file"] == (
        "cover.txt",
        b"Dear team,\n",
    )
    assert svc.await_args_list[1].kwargs["cover_letter_text"] == "Dear team, hello."


@pytest.mark.asyncio
async def test_consent_is_parsed_like_the_upload_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn())
    async with _client(app) as client:
        resp = await _post(client, uuid4(), consent=" True ")
    assert resp.status_code == 202
    assert svc.await_args.kwargs["consent_acknowledged"] is True


@pytest.mark.asyncio
async def test_the_session_user_is_the_audit_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        id=uuid4(),
        cas_username="alice",
        display_name="alice",
        email=None,
        role="recruiter",
        active=True,
        created_at=_NOW,
        last_seen_at=_NOW,
    )
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn(), role=Role.RECRUITER)
    app.dependency_overrides[resolve_user] = lambda: user
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == 202
    kwargs = svc.await_args.kwargs
    assert kwargs["actor_kind"] == "user"
    assert kwargs["actor_user_id"] == user.id
    assert kwargs["actor_service"] is None


@pytest.mark.asyncio
async def test_the_dev_anonymous_identity_audits_as_a_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = User(
        id=_DEV_ADMIN_SENTINEL_ID,
        cas_username="dev-anonymous",
        display_name="dev-anonymous",
        email=None,
        role="admin",
        active=True,
        created_at=_NOW,
        last_seen_at=_NOW,
    )
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn())
    app.dependency_overrides[resolve_user] = lambda: sentinel
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == 202
    kwargs = svc.await_args.kwargs
    assert kwargs["actor_kind"] == "service"
    assert kwargs["actor_user_id"] is None
    assert kwargs["actor_service"] == "dev-anonymous"


# ── RBAC ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _NON_WRITER_ROLES)
async def test_non_writers_are_403_and_nothing_is_touched(
    monkeypatch: pytest.MonkeyPatch, role: Role
) -> None:
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    conn = _mock_conn()
    store = _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq, role=role)
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == 403
    svc.assert_not_awaited()
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_a_recruiter_may_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        resumes_routes.resume_service, "replace_resume_file", AsyncMock()
    )
    app = _build_app(_mock_conn(), role=Role.RECRUITER)
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == 202


# ── service verdicts map to plain statuses; nothing is enqueued ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (ConflictError("résumé is withdrawn — reinstate it first"), 409),
        (NotFoundError("resume not found"), 404),
        (ValueError("consent_acknowledged must be true"), 422),
    ],
)
async def test_service_errors_map_to_their_status_and_do_not_enqueue(
    monkeypatch: pytest.MonkeyPatch, exc: Exception, status: int
) -> None:
    monkeypatch.setattr(
        resumes_routes.resume_service,
        "replace_resume_file",
        AsyncMock(side_effect=exc),
    )
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(_mock_conn(), arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4())
    assert resp.status_code == status
    assert str(exc) in resp.json()["detail"]
    arq.enqueue_job.assert_not_awaited()


# ── validation, through the REAL service: nothing is touched ──────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("consent", ["false", "no", ""])
async def test_consent_must_be_true(consent: str) -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), consent=consent)
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_missing_consent_field_is_422() -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), consent=None)
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_missing_file_is_422() -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), file=None)
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_an_empty_file_is_refused() -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), file=("empty.txt", b"", "text/plain"))
    assert resp.status_code == 422
    assert "empty" in resp.json()["detail"].lower()
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_an_oversize_file_is_413() -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    big = b"a" * (_MAX + 1)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), file=("big.txt", big, "text/plain"))
    assert resp.status_code == 413
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_a_file_of_exactly_the_cap_is_not_refused_for_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary: the cap is inclusive (upload's ``len(data) > cap`` rule)."""
    svc = AsyncMock(return_value=None)
    monkeypatch.setattr(resumes_routes.resume_service, "replace_resume_file", svc)
    app = _build_app(_mock_conn())
    async with _client(app) as client:
        resp = await _post(
            client, uuid4(), file=("edge.txt", b"a" * _MAX, "text/plain")
        )
    assert resp.status_code == 202


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("resume.exe", b"MZ\x90\x00 not a resume"),
        ("resume.png", b"\x89PNG\r\n\x1a\n"),
        ("resume.pdf", b"PK\x03\x04 actually a docx"),
        ("no-extension", _GOOD),
    ],
)
async def test_an_unsupported_or_mismatched_type_is_refused(
    name: str, data: bytes
) -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), file=(name, data, "application/x-foo"))
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bundle.zip", "BUNDLE.ZIP"])
async def test_a_zip_is_rejected_and_never_expanded(name: str) -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(
            client, uuid4(), file=(name, _zip_bytes(), "application/zip")
        )
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_a_combined_taleo_export_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload path refuses a combined Taleo export rather than mis-ingest
    it; a replace must not become the back door. The detector is called through
    the ``combined_export`` MODULE (as ``resume_ingest_service`` does), so this
    patch is what the service sees."""
    reason = "this looks like a combined Taleo export; split it first"
    monkeypatch.setattr(
        combined_export, "looks_like_combined_export", lambda *_a, **_k: reason
    )
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(
            client,
            uuid4(),
            file=("export.pdf", b"%PDF-1.4\nfake combined export\n", "application/pdf"),
        )
    assert resp.status_code == 422
    assert reason in resp.json()["detail"]
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
async def test_a_cover_file_and_cover_text_together_are_refused() -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(
            client,
            uuid4(),
            cover_file=("cover.txt", b"Dear team,\n", "text/plain"),
            cover_text="Dear team, hello.",
        )
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data"),
    [("cover.txt", b""), ("cover.exe", b"MZ\x90\x00"), ("cover.zip", b"PK\x03\x04")],
)
async def test_a_bad_cover_file_refuses_the_whole_request_before_any_blob_write(
    name: str, data: bytes
) -> None:
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    async with _client(app) as client:
        resp = await _post(client, uuid4(), cover_file=(name, data, "text/plain"))
    assert resp.status_code == 422
    _assert_untouched(conn, store, arq)


# ── review fix E: the cap is enforced WHILE reading, not after ─────────────


def _spy_upload_reads(sizes: list[int | None]) -> Any:
    """Record the ``size`` every ``UploadFile.read`` is called with."""
    from starlette.datastructures import UploadFile as _UploadFile

    original = _UploadFile.read

    async def _spy(self: Any, size: int | None = -1) -> bytes:
        sizes.append(size)
        data: bytes = await original(self, size)
        return data

    return patch.object(_UploadFile, "read", _spy)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["file", "cover"])
async def test_an_oversize_upload_is_refused_without_reading_the_whole_body(
    which: str,
) -> None:
    """Security review F2: ``await file.read()`` pulled the entire body into
    memory before the 10 MiB cap was checked. The route must ask for at most
    ``cap + 1`` bytes, which is enough to tell "over", and answer 413."""
    conn, store = _mock_conn(), _mock_store()
    arq = MagicMock(enqueue_job=AsyncMock())
    app = _build_app(conn, store=store, arq=arq)
    big = b"a" * (_MAX + 1)
    sizes: list[int | None] = []
    with _spy_upload_reads(sizes):
        async with _client(app) as client:
            if which == "file":
                resp = await _post(client, uuid4(), file=("big.txt", big, "text/plain"))
            else:
                resp = await _post(
                    client, uuid4(), cover_file=("cover.txt", big, "text/plain")
                )
    assert resp.status_code == 413
    assert sizes, "the route must read the upload"
    assert all(s == _MAX + 1 for s in sizes), sizes
    _assert_untouched(conn, store, arq)
