"""RED — pins the résumé re-parse SQL contract at the module level:

* ``resume_service._RESET_FOR_REPARSE_SQL`` carries every predicate the spec
  requires (reset the five parse-outcome columns, never touch a withdrawn or
  clean row, and gate eligibility on ``failed`` OR ``parsed AND degraded``).
* ``resume_service.reset_for_reparse`` calls it and returns a bool keyed on
  whether a row came back.
* ``reconcile._SELECT_STALLED`` measures staleness from
  ``GREATEST(uploaded_at, COALESCE(reparse_requested_at, uploaded_at))`` — not
  bare ``uploaded_at`` — so a fresh re-parse is not immediately re-queued by
  the reconciler's own next tick.
* ``models/ddl.py`` carries the idempotent ``reparse_requested_at`` ALTER.
* ``schemas/resumes.ResumeReparseOut`` mirrors ``JobReparseOut``'s shape.

None of these names exist yet on this branch — every test below fails at
import (``AttributeError``/``ImportError``) or on a plain string
`in`/`not in` assertion. RED half of the TDD cycle. Real-Postgres behaviour
(does the UPDATE actually apply, does the reconciler actually skip a fresh
retry) is proven in ``test_resume_reparse_pg.py``, not here.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from src.models import ddl
from src.schemas.resumes import ResumeReparseOut
from src.services import resume_service
from src.worker import reconcile


def _squash(sql: str) -> str:
    """Collapse whitespace so a reformatted-but-equivalent SQL string still
    matches a substring assertion."""
    return re.sub(r"\s+", " ", sql).strip().upper()


# ── _RESET_FOR_REPARSE_SQL ────────────────────────────────────────────────


def test_reset_for_reparse_sql_resets_the_five_parse_outcome_columns() -> None:
    sql = _squash(resume_service._RESET_FOR_REPARSE_SQL)
    assert "STATUS = 'UPLOADED'" in sql
    assert "FAILURE_REASON = NULL" in sql
    assert "PARSED = NULL" in sql
    assert "PARSED_AT = NULL" in sql
    assert "RECONCILE_ATTEMPTS = 0" in sql
    assert "REPARSE_REQUESTED_AT = NOW()" in sql


def test_reset_for_reparse_sql_never_touches_a_withdrawn_row() -> None:
    sql = _squash(resume_service._RESET_FOR_REPARSE_SQL)
    assert "WITHDRAWN_AT IS NULL" in sql


def test_reset_for_reparse_sql_gates_on_parsed_or_failed_never_on_degraded() -> None:
    """FLIPPED. Was ``..._gates_on_failed_or_degraded_parsed`` and required a
    ``DEGRADED`` predicate. The PO reversed it (DECISION-LOG 2026-12-07): any
    non-withdrawn ``parsed`` or ``failed`` row — clean included — is
    regenerable, so the degraded predicate must be GONE."""
    sql = _squash(resume_service._RESET_FOR_REPARSE_SQL)
    assert "'FAILED'" in sql
    assert "'PARSED'" in sql
    assert "DEGRADED" not in sql
    assert "WITHDRAWN_AT IS NULL" in sql
    # never touches 'uploaded'/'parsing' — those are in-flight, owned by the
    # reconciler, not this route.
    assert sql.count("'UPLOADED'") == 1  # only the SET clause new status
    assert "'PARSING'" not in sql


def test_reset_for_reparse_sql_returns_the_id() -> None:
    assert "RETURNING ID" in _squash(resume_service._RESET_FOR_REPARSE_SQL)


def test_reset_for_reparse_sql_filters_on_the_given_id() -> None:
    assert "WHERE ID = $1" in _squash(resume_service._RESET_FOR_REPARSE_SQL)


# ── reset_for_reparse (S1: reset + audit + unproject outbox, one txn) ─────

_ACTOR: dict[str, Any] = {
    "actor_kind": "user",
    "actor_user_id": UUID("a11ce000-0000-4000-8000-000000000009"),
    "actor_service": None,
}


def _acm() -> MagicMock:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _conn(row: Any) -> MagicMock:
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=row)
    conn.transaction = MagicMock(return_value=_acm())
    return conn


@pytest.mark.asyncio
async def test_reset_for_reparse_returns_true_when_a_row_comes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_id = uuid4()
    monkeypatch.setattr(
        resume_service.audit_service, "record_audit", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        resume_service.outbox_service, "enqueue_outbox", AsyncMock(return_value=None)
    )
    conn = _conn({"id": resume_id})
    result = await resume_service.reset_for_reparse(conn, resume_id, **_ACTOR)
    assert result is True
    conn.fetchrow.assert_awaited_once_with(
        resume_service._RESET_FOR_REPARSE_SQL, resume_id
    )


@pytest.mark.asyncio
async def test_reset_for_reparse_returns_false_and_writes_nothing_when_ineligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = AsyncMock(return_value=None)
    enqueue = AsyncMock(return_value=None)
    monkeypatch.setattr(resume_service.audit_service, "record_audit", audit)
    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", enqueue)
    conn = _conn(None)
    result = await resume_service.reset_for_reparse(conn, uuid4(), **_ACTOR)
    assert result is False
    audit.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_for_reparse_enqueues_one_unprojected_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_id = uuid4()
    enqueue = AsyncMock(return_value=None)
    monkeypatch.setattr(
        resume_service.audit_service, "record_audit", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", enqueue)
    await resume_service.reset_for_reparse(
        _conn({"id": resume_id}), resume_id, **_ACTOR
    )
    enqueue.assert_awaited_once()
    kwargs = enqueue.await_args.kwargs
    assert kwargs["aggregate"] == "resume"
    assert kwargs["aggregate_id"] == resume_id
    assert kwargs["event_type"] == "resume.unprojected"


@pytest.mark.asyncio
async def test_reset_for_reparse_audits_without_any_pii(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_id = uuid4()
    audit = AsyncMock(return_value=None)
    monkeypatch.setattr(resume_service.audit_service, "record_audit", audit)
    monkeypatch.setattr(
        resume_service.outbox_service, "enqueue_outbox", AsyncMock(return_value=None)
    )
    await resume_service.reset_for_reparse(
        _conn({"id": resume_id}), resume_id, **_ACTOR
    )
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["action"] == "reparse_resume"
    assert kwargs["subject_type"] == "resume"
    assert kwargs["subject_id"] == resume_id
    assert kwargs["actor_kind"] == "user"
    assert kwargs["actor_user_id"] == _ACTOR["actor_user_id"]
    details = kwargs.get("details")
    assert not details or "original_filename" not in details


@pytest.mark.asyncio
async def test_reset_audit_and_outbox_share_the_resets_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins atomicity structurally (the rollback is proven against a real
    Postgres in ``test_resume_reparse_pg.py``): one ``conn.transaction()``
    wrapping reset, audit and outbox, entered before the reset ran."""
    resume_id = uuid4()
    order: list[str] = []
    conn = MagicMock()
    cm = MagicMock()

    async def _enter() -> None:
        order.append("begin")

    async def _exit(*_a: Any) -> bool:
        order.append("commit")
        return False

    cm.__aenter__ = AsyncMock(side_effect=_enter)
    cm.__aexit__ = AsyncMock(side_effect=_exit)
    conn.transaction = MagicMock(return_value=cm)

    async def _fetchrow(*_a: Any) -> dict[str, Any]:
        order.append("reset")
        return {"id": resume_id}

    async def _audit(*_a: Any, **_k: Any) -> None:
        order.append("audit")

    async def _enqueue(*_a: Any, **_k: Any) -> None:
        order.append("outbox")

    conn.fetchrow = _fetchrow
    monkeypatch.setattr(resume_service.audit_service, "record_audit", _audit)
    monkeypatch.setattr(resume_service.outbox_service, "enqueue_outbox", _enqueue)

    await resume_service.reset_for_reparse(conn, resume_id, **_ACTOR)

    conn.transaction.assert_called_once()
    assert order[0] == "begin" and order[-1] == "commit"
    assert order[1:-1] == ["reset", "audit", "outbox"]


# ── reconcile._SELECT_STALLED — the double-enqueue guard ──────────────────


def test_select_stalled_measures_staleness_from_reparse_requested_at_too() -> None:
    """Without this, a fresh re-parse (old ``uploaded_at``, brand new
    ``reparse_requested_at``) is picked up by the very next reconciler tick
    and double-enqueued alongside the user's own in-flight retry."""
    sql = _squash(reconcile._SELECT_STALLED)
    assert "GREATEST(UPLOADED_AT, COALESCE(REPARSE_REQUESTED_AT, UPLOADED_AT))" in sql
    # the bare, un-greatest'd predicate must be gone from the WHERE clause
    stale_predicate = (
        "WHERE STATUS IN ('UPLOADED', 'PARSING') AND WITHDRAWN_AT IS NULL "
        "AND UPLOADED_AT <"
    )
    assert stale_predicate not in sql


def test_select_stalled_orders_on_the_same_greatest_expression() -> None:
    sql = _squash(reconcile._SELECT_STALLED)
    order_clause = sql.split("ORDER BY", 1)[1]
    greatest_expr = "GREATEST(UPLOADED_AT, COALESCE(REPARSE_REQUESTED_AT, UPLOADED_AT))"
    assert greatest_expr in order_clause


# ── DDL ────────────────────────────────────────────────────────────────────


def test_ddl_carries_the_reparse_requested_at_alter() -> None:
    joined = " ".join(ddl._STATEMENTS)
    assert (
        "ALTER TABLE resumes ADD COLUMN IF NOT EXISTS reparse_requested_at "
        "TIMESTAMPTZ" in joined
    )


def test_reparse_requested_at_alter_is_idempotent() -> None:
    stmt = next(s for s in ddl._STATEMENTS if "reparse_requested_at" in s.lower())
    assert "IF NOT EXISTS" in stmt.upper()


# ── ResumeReparseOut ────────────────────────────────────────────────────────


def test_resume_reparse_out_shape() -> None:
    resume_id = uuid4()
    out = ResumeReparseOut(id=resume_id, status="queued")
    assert out.id == resume_id
    assert out.status == "queued"


def test_resume_reparse_out_rejects_extra_fields() -> None:
    with pytest.raises(Exception):  # noqa: B017 — pydantic's own ValidationError
        ResumeReparseOut(id=uuid4(), status="queued", extra_field="nope")  # type: ignore[call-arg]


def test_resume_reparse_out_rejects_a_status_other_than_queued() -> None:
    with pytest.raises(Exception):  # noqa: B017 — pydantic's own ValidationError
        ResumeReparseOut(id=uuid4(), status="done")  # type: ignore[arg-type]
