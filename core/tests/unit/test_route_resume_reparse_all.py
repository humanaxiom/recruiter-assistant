"""RED (S3) — ``POST /jobs/{job_id}/resumes/reparse-all``.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row): a writer
can re-parse every résumé in a job at once. The reset is LAZY: the route only
stamps ``reparse_requested_at`` on the eligible rows (status, the old parse and
the graph projection are untouched) and enqueues ``parse_resume(id, True)``
per row; the worker performs the S1 reset + unproject when it picks the row up.

Interface pinned here (the coder implements it; the names are the contract):

* ``resume_service.stamp_reparse_all(conn, job_id, *, actor_kind,
  actor_user_id, actor_service)`` -> an object with ``queued_ids: list[UUID]``,
  ``skipped_in_flight: int``, ``skipped_withdrawn: int``,
  ``skipped_already_queued: int``. It stamps, writes ONE ``reparse_all_resumes``
  audit row (subject ``job``) in the same transaction, and raises
  ``NotFoundError`` for an unknown job. The route never calls
  ``reset_for_reparse`` itself.
* ``schemas.resumes.ResumeReparseAllOut`` (extra=forbid): ``queued``,
  ``skipped_in_flight``, ``skipped_withdrawn``, ``skipped_already_queued``.
* Route: 202, ``_RESUME_WRITERS`` via ``require_role`` + ``require_session_role``,
  enqueues ``arq.enqueue_job("parse_resume", str(id), True)`` per queued id, no
  ``_job_id`` kwarg, AFTER the stamp.

Real-Postgres behaviour is pinned in ``tests/integration/
test_resume_reparse_all_pg.py``.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from src.api.deps import (
    _DEV_ADMIN_SENTINEL_ID,
    Role,
    get_arq,
    resolve_role,
    resolve_user,
)
from src.api.routes import resumes as resumes_routes
from src.errors import AppError, NotFoundError
from src.models.pool import get_db
from src.schemas import resumes as resume_schemas
from src.schemas.auth import User

_NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)
_NON_WRITER_ROLES: tuple[Role, ...] = (Role.HIRING_MANAGER, Role.AUDITOR)


def _result(
    queued_ids: list[UUID] | None = None,
    *,
    in_flight: int = 0,
    withdrawn: int = 0,
    already_queued: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        queued_ids=queued_ids if queued_ids is not None else [],
        skipped_in_flight=in_flight,
        skipped_withdrawn=withdrawn,
        skipped_already_queued=already_queued,
    )


def _build_app(
    *, arq: MagicMock | None = None, role: Role = Role.ADMIN
) -> tuple[FastAPI, MagicMock]:
    conn = MagicMock(name="conn")
    arq = arq or MagicMock(enqueue_job=AsyncMock())
    app = FastAPI()
    app.include_router(resumes_routes.router)

    async def _get_db_override() -> AsyncIterator[Any]:
        yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[get_arq] = lambda: arq
    app.dependency_overrides[resolve_role] = lambda: role

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app, arq


def _patch_stamp(
    monkeypatch: pytest.MonkeyPatch, result: Any = None, **kwargs: Any
) -> AsyncMock:
    stamp = AsyncMock(
        return_value=result if result is not None else _result(), **kwargs
    )
    monkeypatch.setattr(resumes_routes.resume_service, "stamp_reparse_all", stamp)
    return stamp


async def _post(app: FastAPI, job_id: UUID) -> Any:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(f"/jobs/{job_id}/resumes/reparse-all")


# ── 202 body + counts ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reparse_all_returns_202_with_the_four_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [uuid4(), uuid4(), uuid4()]
    _patch_stamp(monkeypatch, _result(ids, in_flight=2, withdrawn=1, already_queued=4))
    app, _ = _build_app()
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    assert resp.json() == {
        "queued": 3,
        "skipped_in_flight": 2,
        "skipped_withdrawn": 1,
        "skipped_already_queued": 4,
    }


@pytest.mark.asyncio
async def test_reparse_all_with_nothing_eligible_is_202_and_enqueues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_stamp(monkeypatch, _result([], in_flight=1, withdrawn=2))
    app, arq = _build_app()
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    assert resp.json()["queued"] == 0
    arq.enqueue_job.assert_not_awaited()


# ── enqueue contract ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reparse_all_enqueues_parse_resume_with_regenerate_true_per_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [uuid4(), uuid4(), uuid4()]
    _patch_stamp(monkeypatch, _result(ids, in_flight=5, withdrawn=5))
    app, arq = _build_app()
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    assert arq.enqueue_job.await_count == 3
    calls = arq.enqueue_job.await_args_list
    assert [c.args for c in calls] == [("parse_resume", str(i), True) for i in ids]
    # No fixed arq _job_id: a duplicate-suppressing id would silently drop the
    # retry of a row whose first job is still in the result TTL.
    assert all(c.kwargs == {} for c in calls)


@pytest.mark.asyncio
async def test_reparse_all_stamps_before_it_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    rid = uuid4()

    async def _stamp(*_a: Any, **_k: Any) -> SimpleNamespace:
        order.append("stamp")
        return _result([rid])

    async def _enqueue(*_a: Any, **_k: Any) -> None:
        order.append("enqueue")

    monkeypatch.setattr(resumes_routes.resume_service, "stamp_reparse_all", _stamp)
    app, _ = _build_app(arq=MagicMock(enqueue_job=_enqueue))
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    assert order == ["stamp", "enqueue"]


@pytest.mark.asyncio
async def test_reparse_all_is_lazy_the_route_never_resets_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old parse must stay visible, ranked and projected until the worker
    picks the row up: the route itself must not call the S1 reset."""
    _patch_stamp(monkeypatch, _result([uuid4()]))
    reset = AsyncMock(return_value=True)
    monkeypatch.setattr(resumes_routes.resume_service, "reset_for_reparse", reset)
    app, _ = _build_app()
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    reset.assert_not_awaited()


# ── service call / actor ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reparse_all_passes_the_job_id_and_session_user_as_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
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
    stamp = _patch_stamp(monkeypatch)
    app, _ = _build_app(role=Role.RECRUITER)
    app.dependency_overrides[resolve_user] = lambda: user
    resp = await _post(app, job_id)
    assert resp.status_code == 202
    assert stamp.await_args.args[1] == job_id
    kwargs = stamp.await_args.kwargs
    assert kwargs["actor_kind"] == "user"
    assert kwargs["actor_user_id"] == user.id
    assert kwargs["actor_service"] is None


@pytest.mark.asyncio
async def test_reparse_all_by_the_dev_anonymous_identity_audits_as_a_service(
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
    stamp = _patch_stamp(monkeypatch)
    app, _ = _build_app(role=Role.ADMIN)
    app.dependency_overrides[resolve_user] = lambda: sentinel
    resp = await _post(app, uuid4())
    assert resp.status_code == 202
    kwargs = stamp.await_args.kwargs
    assert kwargs["actor_kind"] == "service"
    assert kwargs["actor_user_id"] is None
    assert kwargs["actor_service"] == "dev-anonymous"


# ── 404 / 422 ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reparse_all_404s_for_an_unknown_job_and_enqueues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    _patch_stamp(monkeypatch, side_effect=NotFoundError(f"job {job_id} not found"))
    app, arq = _build_app()
    resp = await _post(app, job_id)
    assert resp.status_code == 404
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_reparse_all_422s_for_a_malformed_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stamp = _patch_stamp(monkeypatch)
    app, _ = _build_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/jobs/not-a-uuid/resumes/reparse-all")
    assert resp.status_code == 422
    stamp.assert_not_awaited()


# ── RBAC ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _NON_WRITER_ROLES)
async def test_reparse_all_403s_for_non_writers_and_touches_nothing(
    monkeypatch: pytest.MonkeyPatch, role: Role
) -> None:
    stamp = _patch_stamp(monkeypatch, _result([uuid4()]))
    app, arq = _build_app(role=role)
    resp = await _post(app, uuid4())
    assert resp.status_code == 403
    stamp.assert_not_awaited()
    arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.ADMIN, Role.RECRUITER])
async def test_reparse_all_succeeds_for_both_writer_roles(
    monkeypatch: pytest.MonkeyPatch, role: Role
) -> None:
    _patch_stamp(monkeypatch)
    app, _ = _build_app(role=role)
    resp = await _post(app, uuid4())
    assert resp.status_code == 202


# ── ResumeReparseAllOut (schema looked up lazily: the file must collect) ──

_FIELDS = ("queued", "skipped_in_flight", "skipped_withdrawn", "skipped_already_queued")


def test_reparse_all_out_has_exactly_the_four_count_fields() -> None:
    assert tuple(resume_schemas.ResumeReparseAllOut.model_fields) == _FIELDS


def test_reparse_all_out_round_trips_the_counts() -> None:
    out = resume_schemas.ResumeReparseAllOut(
        queued=1, skipped_in_flight=2, skipped_withdrawn=3, skipped_already_queued=4
    )
    assert out.model_dump() == {
        "queued": 1,
        "skipped_in_flight": 2,
        "skipped_withdrawn": 3,
        "skipped_already_queued": 4,
    }


def test_reparse_all_out_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        resume_schemas.ResumeReparseAllOut(
            queued=0,
            skipped_in_flight=0,
            skipped_withdrawn=0,
            skipped_already_queued=0,
            resume_ids=[],  # type: ignore[call-arg]
        )


@pytest.mark.parametrize("missing", _FIELDS)
def test_reparse_all_out_requires_every_count(missing: str) -> None:
    data = dict.fromkeys(_FIELDS, 0)
    del data[missing]
    with pytest.raises(ValidationError):
        resume_schemas.ResumeReparseAllOut(**data)


def test_reparse_all_out_rejects_a_non_integer_count() -> None:
    with pytest.raises(ValidationError):
        resume_schemas.ResumeReparseAllOut(
            queued="many",  # type: ignore[arg-type]
            skipped_in_flight=0,
            skipped_withdrawn=0,
            skipped_already_queued=0,
        )
