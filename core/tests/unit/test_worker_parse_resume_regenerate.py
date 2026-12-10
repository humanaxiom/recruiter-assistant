"""RED (S3) — ``parse_resume(ctx, resume_id, regenerate=False)``.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row). Re-parse
all stamps rows lazily; the WORKER does the S1 reset (``resume_service.
reset_for_reparse``: reset + audit + ``resume.unprojected`` in one txn) when it
picks a row up:

* ``regenerate=True`` and ``ctx.get("job_try", 1) == 1`` -> reset first, with
  ``actor_kind="service"``, ``actor_user_id=None``, ``actor_service="worker"``,
  BEFORE the meta read / claim, then the normal claim/parse path.
* ``regenerate=True`` on a retry (``job_try > 1``) -> NO reset (the row is
  already ``uploaded``/``parsing`` from try 1; resetting would be refused and
  would strand it).
* reset refused at run time (withdrawn meanwhile, or already in flight) ->
  return ``"stale"``: no claim, no blob read, no LLM call, no exception.
* ``regenerate=False`` (the default, every existing caller) -> never resets.

All I/O mocked; real-Postgres behaviour is in ``tests/integration/
test_resume_reparse_all_pg.py``.
"""

from __future__ import annotations

import inspect
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.storage.blob_store import BlobNotFound
from src.worker.resume_tasks import parse_resume

_RESET = "src.worker.resume_tasks.resume_service.reset_for_reparse"
_CLAIM = "src.worker.resume_tasks.resume_service.claim_parsing"
_FAIL = "src.worker.resume_tasks.resume_service.record_parse_failure"


def _acm(value: Any = None) -> MagicMock:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=value)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _ctx(*, job_try: int | None = None) -> tuple[dict[str, Any], MagicMock, MagicMock]:
    conn = MagicMock(name="conn")
    conn.fetchrow = AsyncMock(
        return_value={
            "job_id": uuid4(),
            "blob_key": "resumes/abc.pdf",
            "mime_type": "application/pdf",
            "status": "uploaded",
            "cover_letter_blob_key": None,
            "cover_letter_text": None,
            "withdrawn_at": None,
        }
    )
    conn.execute = AsyncMock(return_value="UPDATE 1")
    conn.transaction = MagicMock(return_value=_acm())
    pool = MagicMock(name="pg_pool")
    pool.acquire = MagicMock(return_value=_acm(conn))
    llm = MagicMock(chat_json=AsyncMock())
    blob_store = MagicMock(get=AsyncMock(side_effect=BlobNotFound("gone")))
    ctx: dict[str, Any] = {
        "pg_pool": pool,
        "llm": llm,
        "embedder": MagicMock(embed=AsyncMock()),
        "blob_store": blob_store,
    }
    if job_try is not None:
        ctx["job_try"] = job_try
    return ctx, llm, blob_store


def test_parse_resume_gains_a_defaulted_regenerate_param() -> None:
    param = inspect.signature(parse_resume).parameters["regenerate"]
    assert param.default is False


@pytest.mark.asyncio
async def test_regenerate_on_the_first_try_resets_with_a_worker_service_actor() -> None:
    rid = uuid4()
    ctx, _, _ = _ctx(job_try=1)
    with (
        patch(_RESET, new_callable=AsyncMock, return_value=True) as reset,
        patch(_CLAIM, new_callable=AsyncMock, return_value=True),
        patch(_FAIL, new_callable=AsyncMock),
    ):
        await parse_resume(ctx, str(rid), True)
    reset.assert_awaited_once()
    assert reset.await_args.args[1] == rid
    assert reset.await_args.kwargs == {
        "actor_kind": "service",
        "actor_user_id": None,
        "actor_service": "worker",
    }


@pytest.mark.asyncio
async def test_regenerate_without_job_try_in_ctx_counts_as_the_first_try() -> None:
    ctx, _, _ = _ctx(job_try=None)
    with (
        patch(_RESET, new_callable=AsyncMock, return_value=True) as reset,
        patch(_CLAIM, new_callable=AsyncMock, return_value=True),
        patch(_FAIL, new_callable=AsyncMock),
    ):
        await parse_resume(ctx, str(uuid4()), True)
    reset.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("job_try", [2, 3, 5])
async def test_regenerate_on_a_retry_never_resets_but_still_parses(
    job_try: int,
) -> None:
    ctx, _, blob_store = _ctx(job_try=job_try)
    with (
        patch(_RESET, new_callable=AsyncMock, return_value=True) as reset,
        patch(_CLAIM, new_callable=AsyncMock, return_value=False) as claim,
        patch(_FAIL, new_callable=AsyncMock),
    ):
        await parse_resume(ctx, str(uuid4()), True)
    reset.assert_not_awaited()
    claim.assert_awaited_once()
    blob_store.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_reset_runs_before_the_claim() -> None:
    order: list[str] = []

    async def _reset(*_a: Any, **_k: Any) -> bool:
        order.append("reset")
        return True

    async def _claim(*_a: Any, **_k: Any) -> bool:
        order.append("claim")
        return True

    ctx, _, _ = _ctx(job_try=1)
    with (
        patch(_RESET, _reset),
        patch(_CLAIM, _claim),
        patch(_FAIL, new_callable=AsyncMock),
    ):
        await parse_resume(ctx, str(uuid4()), True)
    assert order == ["reset", "claim"]


@pytest.mark.asyncio
async def test_default_regenerate_false_never_resets() -> None:
    ctx, _, _ = _ctx(job_try=1)
    with (
        patch(_RESET, new_callable=AsyncMock, return_value=True) as reset,
        patch(_CLAIM, new_callable=AsyncMock, return_value=True),
        patch(_FAIL, new_callable=AsyncMock),
    ):
        await parse_resume(ctx, str(uuid4()))
        await parse_resume(ctx, str(uuid4()), False)
    reset.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_reset_skips_cleanly_with_no_io_and_no_exception() -> None:
    """Withdrawn meanwhile, or already in flight: the reset refuses, the task
    returns ``"stale"`` and does not claim, read the blob or call the LLM."""
    ctx, llm, blob_store = _ctx(job_try=1)
    with (
        patch(_RESET, new_callable=AsyncMock, return_value=False) as reset,
        patch(_CLAIM, new_callable=AsyncMock, return_value=True) as claim,
        patch(_FAIL, new_callable=AsyncMock) as fail,
    ):
        result = await parse_resume(ctx, str(uuid4()), True)
    assert result == "stale"
    reset.assert_awaited_once()
    claim.assert_not_awaited()
    fail.assert_not_awaited()
    blob_store.get.assert_not_awaited()
    llm.chat_json.assert_not_awaited()
