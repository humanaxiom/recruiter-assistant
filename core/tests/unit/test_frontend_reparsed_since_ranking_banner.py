"""S2 — the "out of date" banner on a shortlist re-parsed since it was ranked.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md §3, last row): the
shortlist is KEPT and marked out of date.

**Markup hook this file pins** (the spec fixes the wording, the tester chose
the id): the banner is ONE element with ``id="reparsed-since-ranking"`` whose
text reads "1 résumé re-parsed since this ranking. Regenerate." for one and
"N résumés re-parsed since this ranking. Regenerate." for N. It sits INSIDE
``#shortlist-cards`` (so the 3s poll swap refreshes it) and also on the v2
Shortlist tab, which therefore fetches the status. It appears only when the
status carries ``reparsed_since_ranking > 0`` and the shortlist could be read.

The v1 job page is pinned by ``test_frontend_job_page_v1_golden.py``, which
must keep passing unchanged.

Every status payload is a REAL ``ShortlistStatusResponse`` dumped with
``model_dump(mode="json")`` (the BFF sees JSON, never DTOs).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from frontend import api_client
from src.schemas.matching import ShortlistStatusResponse
from tests.unit import job_page_v2_dom as dom
from tests.unit.job_page_v2_dom import JOB_ID, Node

_BANNER_ID = "reparsed-since-ranking"


@pytest.fixture
def client(csrf_client: Any) -> Any:
    return csrf_client


def _status(job_id: Any, n: int) -> dict[str, Any]:
    return ShortlistStatusResponse(job_id=job_id, reparsed_since_ranking=n).model_dump(
        mode="json"
    )


def _banner(root: Node) -> Node | None:
    found = root.find_all(attrs={"id": _BANNER_ID})
    assert len(found) <= 1, "the banner must render at most once"
    return found[0] if found else None


def _words(node: Node) -> str:
    return " ".join(node.text().split())


def _no_slow_job_fetch(monkeypatch: Any) -> None:
    """``_fetch_jd_has_no_requirements`` reads ``get_job`` tolerantly; left
    unstubbed it costs ~8s per render against http://api:8000."""
    monkeypatch.setattr(
        api_client,
        "get_job",
        MagicMock(side_effect=api_client.NotFound("none")),
    )


def _stub_cards(monkeypatch: Any, job_id: Any, n: int) -> None:
    _no_slow_job_fetch(monkeypatch)
    monkeypatch.setattr(
        api_client,
        "list_shortlist",
        MagicMock(return_value=[dom.make_shortlist_entry(1)]),
    )
    monkeypatch.setattr(
        api_client,
        "get_shortlist_status",
        MagicMock(return_value=_status(job_id, n)),
    )


# ── the poll fragment: GET /jobs/<id>/shortlist-cards ─────────────────────


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (1, "1 résumé re-parsed since this ranking. Regenerate."),
        (2, "2 résumés re-parsed since this ranking. Regenerate."),
        (7, "7 résumés re-parsed since this ranking. Regenerate."),
    ],
)
def test_fragment_banner_wording_singular_and_plural(
    monkeypatch: Any, client: Any, n: int, expected: str
) -> None:
    job_id = uuid4()
    _stub_cards(monkeypatch, job_id, n)

    body = client.get(f"/jobs/{job_id}/shortlist-cards").get_data(as_text=True)

    banner = _banner(dom.parse(body))
    assert banner is not None
    assert _words(banner) == expected


def test_fragment_banner_is_inside_the_swapped_container(
    monkeypatch: Any, client: Any
) -> None:
    job_id = uuid4()
    _stub_cards(monkeypatch, job_id, 3)

    body = client.get(f"/jobs/{job_id}/shortlist-cards").get_data(as_text=True)

    root = dom.parse(body)
    container = root.find_all(attrs={"id": "shortlist-cards"})[0]
    banner = _banner(root)
    assert banner is not None
    assert banner.within(container)


def test_fragment_has_no_banner_at_zero(monkeypatch: Any, client: Any) -> None:
    job_id = uuid4()
    _stub_cards(monkeypatch, job_id, 0)

    body = client.get(f"/jobs/{job_id}/shortlist-cards").get_data(as_text=True)

    assert _BANNER_ID not in body
    assert "re-parsed since this ranking" not in body


def test_fragment_has_no_banner_when_the_status_lacks_the_field(
    monkeypatch: Any, client: Any
) -> None:
    """An older API (or a failed status read -> None) must degrade silently."""
    job_id = uuid4()
    _no_slow_job_fetch(monkeypatch)
    monkeypatch.setattr(
        api_client,
        "list_shortlist",
        MagicMock(return_value=[dom.make_shortlist_entry(1)]),
    )
    payload = _status(job_id, 0)
    del payload["reparsed_since_ranking"]
    monkeypatch.setattr(
        api_client, "get_shortlist_status", MagicMock(return_value=payload)
    )

    body = client.get(f"/jobs/{job_id}/shortlist-cards").get_data(as_text=True)

    assert _BANNER_ID not in body


def test_fragment_has_no_banner_when_the_status_is_unavailable(
    monkeypatch: Any, client: Any
) -> None:
    job_id = uuid4()
    _no_slow_job_fetch(monkeypatch)
    monkeypatch.setattr(
        api_client,
        "list_shortlist",
        MagicMock(return_value=[dom.make_shortlist_entry(1)]),
    )
    monkeypatch.setattr(
        api_client,
        "get_shortlist_status",
        MagicMock(side_effect=api_client.BackendUnavailable("down")),
    )

    body = client.get(f"/jobs/{job_id}/shortlist-cards").get_data(as_text=True)

    assert _BANNER_ID not in body


# ── the full shortlist page: GET /jobs/<id>/shortlist ─────────────────────


def test_full_page_shows_the_banner(monkeypatch: Any, client: Any) -> None:
    job_id = uuid4()
    _stub_cards(monkeypatch, job_id, 1)
    monkeypatch.setattr(
        api_client, "list_resumes", MagicMock(return_value=[{"status": "parsed"}])
    )

    body = client.get(f"/jobs/{job_id}/shortlist").get_data(as_text=True)

    banner = _banner(dom.parse(body))
    assert banner is not None
    assert _words(banner) == "1 résumé re-parsed since this ranking. Regenerate."


# ── the v2 Shortlist tab ──────────────────────────────────────────────────


def _get_tab(client: Any, tab: str = "shortlist") -> Node:
    resp = client.get(
        f"/jobs/{JOB_ID}?tab={tab}", headers={"Cookie": "ra_session=tok-live"}
    )
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200, body[:400]
    return dom.parse(body)


def _install_v2(monkeypatch: Any, n: int | Exception) -> MagicMock:
    dom.install(monkeypatch)
    dom.stub_shortlist(monkeypatch, [dom.make_shortlist_entry(1)])
    spy = MagicMock(
        return_value=_status(JOB_ID, n) if isinstance(n, int) else None,
        side_effect=n if isinstance(n, Exception) else None,
    )
    monkeypatch.setattr(api_client, "get_shortlist_status", spy)
    return spy


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (1, "1 résumé re-parsed since this ranking. Regenerate."),
        (4, "4 résumés re-parsed since this ranking. Regenerate."),
    ],
)
def test_v2_shortlist_tab_shows_the_banner(
    monkeypatch: Any, client: Any, n: int, expected: str
) -> None:
    _install_v2(monkeypatch, n)

    root = _get_tab(client)

    tab = dom.tab_root(root, "shortlist")
    assert tab is not None
    banner = _banner(root)
    assert banner is not None
    assert banner.within(tab)
    assert _words(banner) == expected


@pytest.mark.parametrize("n", [0, 3])
def test_v2_shortlist_tab_rows_stay_inside_an_ordered_list(
    monkeypatch: Any, client: Any, n: int
) -> None:
    """S2's green commit typed the list's opening tag as ``<olstyle=...>``: the
    banner tests passed while every ranked row lost its ``<ol>`` (and its
    list-style reset). The rows must still sit inside one ``<ol>``."""
    _install_v2(monkeypatch, n)

    root = _get_tab(client)

    tab = dom.tab_root(root, "shortlist")
    assert tab is not None
    lists = tab.find_all("ol")
    assert len(lists) == 1
    rows = tab.find_all("li", {"data-shortlist-row": None})
    assert rows
    assert all(row.within(lists[0]) for row in rows)


def test_v2_shortlist_tab_has_no_banner_at_zero(monkeypatch: Any, client: Any) -> None:
    spy = _install_v2(monkeypatch, 0)

    root = _get_tab(client)

    spy.assert_called_once()
    assert _banner(root) is None


def test_v2_shortlist_tab_survives_an_unavailable_status(
    monkeypatch: Any, client: Any
) -> None:
    """A transient outage of just the status endpoint degrades to no banner,
    never a 500 (same tolerance as the full shortlist page)."""
    _install_v2(monkeypatch, api_client.BackendUnavailable("down"))

    root = _get_tab(client)

    assert dom.tab_root(root, "shortlist") is not None
    assert _banner(root) is None


def test_v2_shortlist_tab_has_no_banner_when_the_list_cannot_be_read(
    monkeypatch: Any, client: Any
) -> None:
    _install_v2(monkeypatch, 3)
    dom.stub_shortlist(monkeypatch, api_client.BackendUnavailable("down"))

    root = _get_tab(client)

    assert "could not be loaded" in root.text()
    assert _banner(root) is None


@pytest.mark.parametrize("tab", ["overview", "candidates", "requirements", "settings"])
def test_other_v2_tabs_neither_fetch_the_status_nor_show_the_banner(
    monkeypatch: Any, client: Any, tab: str
) -> None:
    spy = _install_v2(monkeypatch, 3)

    root = _get_tab(client, tab)

    spy.assert_not_called()
    assert _banner(root) is None
