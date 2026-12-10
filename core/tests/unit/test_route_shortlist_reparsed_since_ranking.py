"""S2 — ``GET /jobs/{id}/shortlist/status`` carries ``reparsed_since_ranking``.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row): a shortlist
is kept when a résumé is re-parsed after it was generated, and is marked out of
date. The marker is derived: ``shortlist_service.count_reparsed_since_ranking
(conn, job_id) -> int`` (proved against real Postgres in
``tests/integration/test_reparsed_since_ranking_pg.py``); this file pins the
schema field and the route wiring with the service mocked.

Contract: ``ShortlistStatusResponse.reparsed_since_ranking: int = 0``; the route
fills it in on BOTH return paths (state present and ``state is None``); it is
scoped exactly like the state read — an unassigned or nonexistent job 404s out
of ``get_shortlist_state`` BEFORE any count is taken.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from src.api.deps import Role, get_arq, resolve_role, resolve_user
from src.api.routes import shortlist as shortlist_routes
from src.errors import AppError, NotFoundError
from src.models.pool import get_db
from src.schemas.auth import User
from src.schemas.matching import ShortlistStatusResponse

_NOW = dt.datetime(2026, 12, 7, tzinfo=dt.UTC)


def _acm() -> MagicMock:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _mock_conn() -> MagicMock:
    conn = MagicMock(name="conn")
    conn.fetchrow = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value="UPDATE 1")
    conn.transaction = MagicMock(return_value=_acm())
    return conn


def _build_app(conn: MagicMock, *, role: Role = Role.ADMIN) -> FastAPI:
    app = FastAPI()
    app.include_router(shortlist_routes.router)

    async def _get_db_override() -> AsyncIterator[Any]:
        yield conn

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[get_arq] = lambda: MagicMock(enqueue_job=AsyncMock())
    app.dependency_overrides[resolve_role] = lambda: role

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content={"detail": exc.message, "code": exc.code}
        )

    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


class _State:
    state = "ranking"
    reason = None
    at = _NOW
    rerun_requested = False


# ── the schema ────────────────────────────────────────────────────────────


def test_schema_defaults_reparsed_since_ranking_to_zero() -> None:
    resp = ShortlistStatusResponse(job_id=uuid4())
    assert resp.reparsed_since_ranking == 0


def test_schema_carries_the_count_in_json_mode() -> None:
    resp = ShortlistStatusResponse(job_id=uuid4(), reparsed_since_ranking=3)
    assert resp.model_dump(mode="json")["reparsed_since_ranking"] == 3


def test_schema_still_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ShortlistStatusResponse.model_validate(
            {"job_id": str(uuid4()), "reparsed_since_ranking": 1, "bogus": 1}
        )


# ── the route ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_route_returns_the_count_when_state_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    conn = _mock_conn()
    app = _build_app(conn)
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "get_shortlist_state",
        AsyncMock(return_value=None),
    )
    count = AsyncMock(return_value=2)
    monkeypatch.setattr(
        shortlist_routes.shortlist_service, "count_reparsed_since_ranking", count
    )

    async with _client(app) as client:
        resp = await client.get(f"/jobs/{job_id}/shortlist/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] is None
    assert body["reparsed_since_ranking"] == 2
    count.assert_awaited_once()
    args = list(count.await_args.args) + list(count.await_args.kwargs.values())
    assert job_id in args


@pytest.mark.asyncio
async def test_route_returns_the_count_alongside_a_live_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    conn = _mock_conn()
    app = _build_app(conn)
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "get_shortlist_state",
        AsyncMock(return_value=_State()),
    )
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "count_reparsed_since_ranking",
        AsyncMock(return_value=5),
    )

    async with _client(app) as client:
        resp = await client.get(f"/jobs/{job_id}/shortlist/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ranking"
    assert body["reparsed_since_ranking"] == 5


@pytest.mark.asyncio
async def test_route_reports_zero_when_nothing_is_out_of_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    app = _build_app(_mock_conn())
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "get_shortlist_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "count_reparsed_since_ranking",
        AsyncMock(return_value=0),
    )

    async with _client(app) as client:
        resp = await client.get(f"/jobs/{job_id}/shortlist/status")

    assert resp.status_code == 200
    assert resp.json()["reparsed_since_ranking"] == 0


@pytest.mark.asyncio
async def test_route_404s_without_counting_when_the_state_read_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped like the state read: an unassigned/nonexistent job 404s out of
    ``get_shortlist_state``; the count must not be taken (or leaked) first."""
    job_id = uuid4()
    app = _build_app(_mock_conn())
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "get_shortlist_state",
        AsyncMock(side_effect=NotFoundError(f"job {job_id} not found")),
    )
    count = AsyncMock(return_value=9)
    monkeypatch.setattr(
        shortlist_routes.shortlist_service, "count_reparsed_since_ranking", count
    )

    async with _client(app) as client:
        resp = await client.get(f"/jobs/{job_id}/shortlist/status")

    assert resp.status_code == 404
    assert "reparsed_since_ranking" not in resp.text
    count.assert_not_awaited()


@pytest.mark.asyncio
async def test_hiring_manager_session_reads_the_count_after_a_scoped_state_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    app = _build_app(_mock_conn(), role=Role.HIRING_MANAGER)
    manager = User(
        id=uuid4(),
        cas_username="hm",
        display_name="hm",
        email=None,
        role="hiring_manager",
        active=True,
        created_at=_NOW,
        last_seen_at=_NOW,
    )
    app.dependency_overrides[resolve_user] = lambda: manager
    get_state = AsyncMock(return_value=None)
    monkeypatch.setattr(
        shortlist_routes.shortlist_service, "get_shortlist_state", get_state
    )
    monkeypatch.setattr(
        shortlist_routes.shortlist_service,
        "count_reparsed_since_ranking",
        AsyncMock(return_value=1),
    )

    async with _client(app) as client:
        resp = await client.get(f"/jobs/{job_id}/shortlist/status")

    assert resp.status_code == 200
    assert resp.json()["reparsed_since_ranking"] == 1
    assert get_state.await_args.kwargs.get("user_id") == manager.id
