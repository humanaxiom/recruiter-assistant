"""S4 -- every résumé row can be opened and re-parsed, and a job can re-parse all.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md section 3, last row).
RED: ``resumes_table.html`` has no Actions column, ``ResumeListItem`` has no
``reparse_queued``, ``api_client.reparse_all`` and the ``resumes_reparse_all``
route do not exist, and the Candidates tab has no "Re-parse all" card.

**Interface this file pins (the coder must follow it):**

* context var ``resume_row_actions`` (unset in v1, so v1 stays byte-identical):
  passed true by the v2 Candidates tab render and by the ``resumes_table`` poll
  route when ``_use_job_page_v2()`` AND the session is a writer. It is false for
  a non-writer, so a reader sees the unchanged four-column table;
* with it true the table gains a fifth header ``Actions``. Every row has an
  ``<a>`` "Open" whose href ends ``/resumes/<id>``; a row that is parsed or failed
  and not withdrawn also has ONE ``<form method=post>`` whose action ends
  ``/resumes/<id>/reparse`` carrying hidden ``csrf_token`` (the PAGE token, never
  a per-row one-shot token), ``job_id`` (the job's UUID) and ``back`` =
  ``candidates``. Uploaded/parsing rows and withdrawn rows get no form;
* a row with ``reparse_queued`` carries ``<span class="pill pill-reparse-queued">
  re-parse queued</span>`` (only when ``resume_row_actions``, so v1 is unchanged);
* ``_any_resume_pending`` also returns true for a row with ``reparse_queued``;
* Candidates tab "Re-parse all" card: an element ``data-reparse-all`` (writers
  only), INSIDE ``data-job-tab="candidates"`` and OUTSIDE ``#resumes-table``,
  holding ONE form posting to ``/jobs/<id>/resumes/reparse-all`` (endpoint
  ``resumes_reparse_all``) with the page token, plus a hint matching
  ``about N minutes`` that mentions "Generate shortlist";
* ``api_client.reparse_all(job_id, *, client=None)`` POSTs
  ``/jobs/{id}/resumes/reparse-all`` and returns the JSON body;
* ``POST resumes_reparse_all`` calls ``api_client.reparse_all(job_id)`` once,
  flashes ``Queued Q for re-parse. Skipped: I in progress, W withdrawn, A already
  queued.`` and redirects via ``_job_page_url`` (``?tab=candidates`` in v2);
  NotFound -> 404, BackendUnavailable -> 503, BadRequest -> its status code;
* the row form POSTs to the EXISTING ``resume_reparse`` endpoint. With a hidden
  ``job_id`` (UUID-parsed; a non-UUID is a 400 and nothing is called) and
  ``back=candidates`` it redirects to ``_job_page_url(job_id)``; any other
  ``back`` or any ``next`` is ignored and cannot send the browser off-site.
  Without ``job_id`` the old redirect to the résumé page is unchanged.

Fixtures come from ``tests/unit/job_page_v2_dom.py`` (DTO-built, JSON mode).
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest

from frontend import api_client, csrf
from frontend import app as frontend_app_module
from tests.e2e.driver import page_token
from tests.unit import job_page_v2_dom as dom
from tests.unit.job_page_v2_dom import JOB_ID, Node

_WRITER_ROLES: tuple[str | None, ...] = ("admin", "recruiter", None)
_READER_ROLES: tuple[str, ...] = ("hiring_manager", "auditor")
_SIZES = (3, 32, 50)
_COOKIE = {"Cookie": "ra_session=tok-live"}
_COUNTS: dict[str, int] = {
    "queued": 3,
    "skipped_in_flight": 1,
    "skipped_withdrawn": 2,
    "skipped_already_queued": 4,
}
_FLASH = "Queued 3 for re-parse. Skipped: 1 in progress, 2 withdrawn, 4 already queued."


@pytest.fixture
def client(csrf_client: Any) -> Any:
    return csrf_client


def _get(client: Any, url: str, *, status: int = 200) -> str:
    resp = client.get(url, headers=_COOKIE)
    body = resp.get_data(as_text=True)
    assert resp.status_code == status, body[:400]
    return body


def _table(body: str) -> Node:
    root = dom.parse(body)
    table = root.find(attrs={"id": "resumes-table"})
    assert table is not None, "no #resumes-table"
    return table


def _tab_table(client: Any) -> Node:
    return _table(_get(client, f"/jobs/{JOB_ID}?tab=candidates"))


def _poll_table(client: Any) -> Node:
    return _table(_get(client, f"/jobs/{JOB_ID}/resumes-table"))


def _headers(table: Node) -> list[str]:
    return [th.text() for th in table.find_all("th")]


def _row(table: Node, resume: dict[str, Any]) -> Node:
    for tr in table.find_all("tbody")[0].find_all("tr"):
        if resume["original_filename"] in tr.text():
            return tr
    raise AssertionError(f"no row for {resume['original_filename']}")


def _reparse_forms(node: Node) -> list[Node]:
    return [
        f
        for f in node.find_all("form")
        if (f.get("action") or "").endswith("/reparse")
        and (f.get("method") or "").lower() == "post"
    ]


def _slots(client: Any) -> dict[str, str]:
    with client.session_transaction() as sess:
        stored = sess.get(csrf.SESSION_KEY)
    return dict(stored) if isinstance(stored, dict) else {}


# ── the table's Actions column (v2 Candidates tab) ──────────────────────────


@pytest.mark.parametrize("role", _WRITER_ROLES)
def test_a_writer_sees_an_actions_column_with_open_on_every_row(
    client: Any, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    rows = [dom.make_resume(1), dom.make_resume(2, status="failed", parsed_at=None)]
    dom.install(monkeypatch, role=role, resumes=rows)
    table = _tab_table(client)
    assert _headers(table) == ["Candidate", "File", "Status", "Uploaded", "Actions"]
    for resume in rows:
        links = _row(table, resume).find_all("a")
        opens = [a for a in links if a.text() == "Open"]
        assert len(opens) == 1
        assert (opens[0].get("href") or "").endswith(f"/resumes/{resume['id']}")


@pytest.mark.parametrize("status", ["parsed", "failed"])
def test_a_parsed_or_failed_row_has_one_reparse_form_with_the_page_token(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    resume = dom.make_resume(1, status=status, parsed_at=None)
    dom.install(monkeypatch, resumes=[resume])
    body = _get(client, f"/jobs/{JOB_ID}?tab=candidates")
    row = _row(_table(body), resume)
    forms = _reparse_forms(row)
    assert len(forms) == 1
    form = forms[0]
    assert (form.get("action") or "").endswith(f"/resumes/{resume['id']}/reparse")
    hidden = dom.hidden_inputs(form)
    assert hidden.get("csrf_token") == page_token(body)
    assert hidden.get("job_id") == str(JOB_ID)
    assert hidden.get("back") == "candidates"
    assert "next" not in hidden, "no free-form redirect target"


def test_a_clean_parse_and_a_degraded_parse_both_have_a_reparse_form(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = dom.make_resume(1)
    degraded = dom.make_resume(2, degraded=True)
    dom.install(monkeypatch, resumes=[clean, degraded])
    table = _tab_table(client)
    assert len(_reparse_forms(_row(table, clean))) == 1
    assert len(_reparse_forms(_row(table, degraded))) == 1


@pytest.mark.parametrize("status", ["uploaded", "parsing"])
def test_an_in_flight_row_has_open_but_no_reparse_form(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    resume = dom.make_resume(1, status=status, parsed_at=None)
    dom.install(monkeypatch, resumes=[resume])
    row = _row(_tab_table(client), resume)
    assert _reparse_forms(row) == []
    assert [a.text() for a in row.find_all("a")] == ["Open"]


@pytest.mark.parametrize("status", ["parsed", "failed"])
def test_a_withdrawn_row_has_open_but_no_reparse_form(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    resume = dom.make_resume(
        1, status=status, withdrawn_at="2026-11-20T12:00:00+00:00", parsed_at=None
    )
    dom.install(monkeypatch, resumes=[resume])
    row = _row(_tab_table(client), resume)
    assert _reparse_forms(row) == []
    assert [a.text() for a in row.find_all("a")] == ["Open"]


@pytest.mark.parametrize("role", _READER_ROLES)
def test_a_reader_gets_no_reparse_form_and_no_reparse_all_card(
    client: Any, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    dom.install(monkeypatch, role=role, resumes=[dom.make_resume(1)])
    body = _get(client, f"/jobs/{JOB_ID}?tab=candidates")
    root = dom.parse(body)
    assert _reparse_forms(root) == []
    assert root.find(attrs={"data-reparse-all": None}) is None
    assert "/resumes/reparse-all" not in body


# ── the pill ────────────────────────────────────────────────────────────────


def test_a_queued_row_shows_the_reparse_queued_pill_and_others_do_not(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued = dom.make_resume(1, reparse_queued=True)
    quiet = dom.make_resume(2)
    dom.install(monkeypatch, resumes=[queued, quiet])
    table = _tab_table(client)
    pills = [
        n
        for n in _row(table, queued).find_all("span")
        if "pill-reparse-queued" in (n.get("class") or "")
    ]
    assert [p.text() for p in pills] == ["re-parse queued"]
    assert "re-parse queued" not in _row(table, quiet).text()


def test_a_queued_row_still_keeps_its_parsed_pill(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lazy re-parse: the row is still `parsed`; the new pill is additional."""
    queued = dom.make_resume(1, reparse_queued=True)
    dom.install(monkeypatch, resumes=[queued])
    row_text = _row(_tab_table(client), queued).text()
    assert "parsed" in row_text
    assert "re-parse queued" in row_text


# ── polling ────────────────────────────────────────────────────────────────


_PENDING_CASES: list[tuple[list[dict[str, Any]], bool]] = [
    ([{}], False),
    ([{"status": "failed", "parsed_at": None}], False),
    ([{"reparse_queued": True}], True),
    ([{}, {"reparse_queued": True}], True),
    ([{"status": "uploaded", "parsed_at": None}], True),
    ([{"status": "parsing", "parsed_at": None}], True),
    ([], False),
]


@pytest.mark.parametrize(("overrides", "expected"), _PENDING_CASES)
def test_any_resume_pending_counts_a_queued_reparse(
    overrides: list[dict[str, Any]], expected: bool
) -> None:
    # Built inside the test so a missing field fails THIS test, not collection.
    rows = [dom.make_resume(i, **over) for i, over in enumerate(overrides, 1)]
    assert frontend_app_module._any_resume_pending(rows) is expected


def test_the_table_keeps_polling_while_a_reparse_is_queued(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch, resumes=[dom.make_resume(1, reparse_queued=True)])
    tab = _tab_table(client)
    poll = _poll_table(client)
    for table in (tab, poll):
        assert table.get("hx-trigger") == "every 3s"
        assert (table.get("hx-get") or "").endswith(f"/jobs/{JOB_ID}/resumes-table")


def test_the_table_stops_polling_when_nothing_is_queued_or_in_flight(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch, resumes=[dom.make_resume(1), dom.make_resume(2)])
    assert _tab_table(client).get("hx-trigger") is None
    assert _poll_table(client).get("hx-trigger") is None


# ── the poll route keeps the Actions column under v2 ────────────────────────


@pytest.mark.parametrize("role", _WRITER_ROLES)
def test_the_poll_route_keeps_actions_for_a_v2_writer(
    client: Any, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    queued = dom.make_resume(1, reparse_queued=True)
    dom.install(monkeypatch, role=role, resumes=[queued, dom.make_resume(2)])
    table = _poll_table(client)
    assert _headers(table) == ["Candidate", "File", "Status", "Uploaded", "Actions"]
    assert len(_reparse_forms(table)) == 2
    assert "re-parse queued" in _row(table, queued).text()


@pytest.mark.parametrize("role", _READER_ROLES)
def test_the_poll_route_gives_a_v2_reader_no_actions(
    client: Any, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    dom.install(monkeypatch, role=role, resumes=[dom.make_resume(1)])
    table = _poll_table(client)
    assert _headers(table) == ["Candidate", "File", "Status", "Uploaded"]
    assert _reparse_forms(table) == []


def test_the_poll_route_with_the_flag_off_is_the_unchanged_v1_table(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    resume = dom.make_resume(1, reparse_queued=True)
    dom.install(monkeypatch, flag=False, resumes=[resume])
    table = _poll_table(client)
    assert _headers(table) == ["Candidate", "File", "Status", "Uploaded"]
    assert _reparse_forms(table) == []
    assert "re-parse queued" not in table.text()


def test_the_v1_job_page_table_is_unchanged_even_for_a_queued_row(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(
        monkeypatch, flag=False, resumes=[dom.make_resume(1, reparse_queued=True)]
    )
    table = _table(_get(client, f"/jobs/{JOB_ID}"))
    assert _headers(table) == ["Candidate", "File", "Status", "Uploaded"]
    assert _reparse_forms(table) == []
    assert "re-parse queued" not in table.text()


# ── no one-shot tokens at scale ─────────────────────────────────────────────


@pytest.mark.parametrize("size", _SIZES)
def test_the_tab_mints_no_per_row_token_at_scale(
    client: Any, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    rows = [dom.make_resume(i) for i in range(1, size + 1)]
    dom.install(monkeypatch, resumes=rows)
    body = _get(client, f"/jobs/{JOB_ID}?tab=candidates")
    forms = _reparse_forms(_table(body))
    assert len(forms) == size
    page = page_token(body)
    assert page
    assert {dom.hidden_inputs(f).get("csrf_token") for f in forms} == {page}
    assert _slots(client) == {}, "a row form must not mint a one-shot token"


@pytest.mark.parametrize("size", _SIZES)
def test_the_poll_fragment_mints_no_per_row_token_at_scale(
    client: Any, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    rows = [dom.make_resume(i) for i in range(1, size + 1)]
    dom.install(monkeypatch, resumes=rows)
    body = _get(client, f"/jobs/{JOB_ID}/resumes-table")
    forms = _reparse_forms(_table(body))
    assert len(forms) == size
    assert {dom.hidden_inputs(f).get("csrf_token") for f in forms} == {
        "test-only-page-token"
    }
    assert _slots(client) == {}


@pytest.mark.parametrize("size", _SIZES)
def test_the_slot_count_with_an_export_is_still_exactly_one(
    client: Any, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    rows = [dom.make_resume(i) for i in range(1, size + 1)]
    dom.install(monkeypatch, resumes=rows, export=dom.make_export("ready"))
    _get(client, f"/jobs/{JOB_ID}?tab=candidates")
    assert len(_slots(client)) == 1
    assert len(_slots(client)) < csrf.MAX_TOKENS_PER_SESSION


# ── the Re-parse all card ───────────────────────────────────────────────────


@pytest.mark.parametrize("role", _WRITER_ROLES)
def test_a_writer_sees_the_reparse_all_card_with_one_form(
    client: Any, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    dom.install(monkeypatch, role=role, resumes=[dom.make_resume(1)])
    body = _get(client, f"/jobs/{JOB_ID}?tab=candidates")
    root = dom.parse(body)
    tab = dom.tab_root(root)
    assert tab is not None
    card = tab.find(attrs={"data-reparse-all": None})
    assert card is not None
    assert tab.find_all(attrs={"data-reparse-all": None}) == [card]
    forms = dom.forms_posting_to(card, f"/jobs/{JOB_ID}/resumes/reparse-all")
    assert len(forms) == 1
    assert dom.hidden_inputs(forms[0]).get("csrf_token") == page_token(body)
    table = tab.find(attrs={"id": "resumes-table"})
    assert table is not None
    assert not card.within(table), "the card must not live inside the polled table"


def test_the_reparse_all_hint_gives_a_minutes_estimate_and_the_shortlist_wait(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch, resumes=[dom.make_resume(i) for i in range(1, 9)])
    tab = dom.tab_root(dom.parse(_get(client, f"/jobs/{JOB_ID}?tab=candidates")))
    assert tab is not None
    card = tab.find(attrs={"data-reparse-all": None})
    assert card is not None
    text = card.text()
    assert re.search(r"about \d+ minutes", text), text
    assert "Generate shortlist" in text


def test_the_reparse_all_estimate_grows_with_the_number_of_resumes(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def minutes(n: int) -> int:
        dom.install(monkeypatch, resumes=[dom.make_resume(i) for i in range(1, n + 1)])
        tab = dom.tab_root(dom.parse(_get(client, f"/jobs/{JOB_ID}?tab=candidates")))
        assert tab is not None
        card = tab.find(attrs={"data-reparse-all": None})
        assert card is not None
        match = re.search(r"about (\d+) minutes", card.text())
        assert match, card.text()
        return int(match.group(1))

    assert minutes(40) > minutes(8) > 0


@pytest.mark.parametrize("tab", ["overview", "requirements", "shortlist", "settings"])
def test_no_other_tab_renders_the_reparse_all_card(
    client: Any, monkeypatch: pytest.MonkeyPatch, tab: str
) -> None:
    dom.install(monkeypatch, resumes=[dom.make_resume(1)])
    root = dom.parse(_get(client, f"/jobs/{JOB_ID}?tab={tab}"))
    assert root.find(attrs={"data-reparse-all": None}) is None
    assert dom.forms_posting_to(root, "/resumes/reparse-all") == []


# ── api_client.reparse_all ──────────────────────────────────────────────────


def _http(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")


def test_api_client_reparse_all_posts_and_returns_the_counts() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(202, json=_COUNTS)

    result = api_client.reparse_all(JOB_ID, client=_http(handler))
    assert captured == {
        "method": "POST",
        "path": f"/jobs/{JOB_ID}/resumes/reparse-all",
    }
    assert result == _COUNTS


def test_api_client_reparse_all_raises_not_found_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "job not found"})

    with pytest.raises(api_client.NotFound):
        api_client.reparse_all(JOB_ID, client=_http(handler))


# ── POST /jobs/<id>/resumes/reparse-all ─────────────────────────────────────


def test_reparse_all_route_calls_the_api_once_and_redirects_to_the_tab(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch)
    spy = MagicMock(return_value=_COUNTS)
    monkeypatch.setattr(api_client, "reparse_all", spy)
    resp = client.post(f"/jobs/{JOB_ID}/resumes/reparse-all")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/jobs/{JOB_ID}?tab=candidates")
    spy.assert_called_once()
    assert spy.call_args.args[0] == JOB_ID


def test_reparse_all_route_flashes_how_many_were_queued_and_skipped(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch)
    monkeypatch.setattr(api_client, "reparse_all", MagicMock(return_value=_COUNTS))
    resp = client.post(f"/jobs/{JOB_ID}/resumes/reparse-all", follow_redirects=True)
    assert resp.status_code == 200
    root = dom.parse(resp.get_data(as_text=True))
    assert dom.tab_root(root) is not None, "did not land on the Candidates tab"
    flashes = [li.text() for li in root.find_all("li", {"class": "flash"})]
    assert flashes == [_FLASH]


def test_reparse_all_route_with_nothing_queued_still_says_so(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch)
    zero = {k: 0 for k in _COUNTS}
    monkeypatch.setattr(api_client, "reparse_all", MagicMock(return_value=zero))
    resp = client.post(f"/jobs/{JOB_ID}/resumes/reparse-all", follow_redirects=True)
    root = dom.parse(resp.get_data(as_text=True))
    flashes = [li.text() for li in root.find_all("li", {"class": "flash"})]
    assert flashes == [
        "Queued 0 for re-parse. Skipped: 0 in progress, 0 withdrawn, 0 already queued."
    ]


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (api_client.NotFound("no job"), 404),
        (api_client.BackendUnavailable("down"), 503),
        (api_client.BadRequest("nope", status_code=403, detail="forbidden"), 403),
    ],
)
def test_reparse_all_route_maps_backend_failures(
    client: Any, monkeypatch: pytest.MonkeyPatch, exc: Exception, status: int
) -> None:
    dom.install(monkeypatch)
    monkeypatch.setattr(api_client, "reparse_all", MagicMock(side_effect=exc))
    resp = client.post(f"/jobs/{JOB_ID}/resumes/reparse-all")
    assert resp.status_code == status


def test_reparse_all_route_rejects_a_non_uuid_job_id(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = MagicMock(return_value=_COUNTS)
    monkeypatch.setattr(api_client, "reparse_all", spy)
    resp = client.post("/jobs/not-a-uuid/resumes/reparse-all")
    assert resp.status_code == 404
    spy.assert_not_called()


# ── the row form: POST /resumes/<id>/reparse from the table ─────────────────


def _row_post(client: Any, resume_id: UUID, **form: str) -> Any:
    return client.post(f"/resumes/{resume_id}/reparse", data=form)


def test_row_reparse_with_a_job_id_returns_to_the_candidates_tab(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch)
    resume_id = uuid4()
    spy = MagicMock(return_value={"id": str(resume_id), "status": "queued"})
    monkeypatch.setattr(api_client, "reparse_resume", spy)
    resp = _row_post(client, resume_id, job_id=str(JOB_ID), back="candidates")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/jobs/{JOB_ID}?tab=candidates")
    spy.assert_called_once()
    assert spy.call_args.args[0] == resume_id


def test_row_reparse_with_the_flag_off_returns_to_the_bare_job_url(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom.install(monkeypatch, flag=False)
    monkeypatch.setattr(api_client, "reparse_resume", MagicMock(return_value={}))
    resp = _row_post(client, uuid4(), job_id=str(JOB_ID), back="candidates")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/jobs/{JOB_ID}")


@pytest.mark.parametrize("bad", ["not-a-uuid", "../../etc", "1; DROP TABLE", " "])
def test_row_reparse_rejects_a_non_uuid_job_id_with_400(
    client: Any, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    dom.install(monkeypatch)
    spy = MagicMock(return_value={})
    monkeypatch.setattr(api_client, "reparse_resume", spy)
    resp = _row_post(client, uuid4(), job_id=bad, back="candidates")
    assert resp.status_code == 400
    spy.assert_not_called()


@pytest.mark.parametrize(
    "form",
    [
        {"job_id": str(JOB_ID), "back": "https://evil.example/x"},
        {"job_id": str(JOB_ID), "back": "//evil.example/x"},
        {"job_id": str(JOB_ID), "back": "candidates", "next": "https://evil.example/"},
        {"job_id": str(JOB_ID), "next": "https://evil.example/"},
        {"next": "https://evil.example/"},
        {"back": "https://evil.example/"},
    ],
)
def test_row_reparse_cannot_redirect_off_site(
    client: Any, monkeypatch: pytest.MonkeyPatch, form: dict[str, str]
) -> None:
    dom.install(monkeypatch)
    monkeypatch.setattr(api_client, "reparse_resume", MagicMock(return_value={}))
    resp = _row_post(client, uuid4(), **form)
    assert resp.status_code in (302, 400)
    if resp.status_code == 302:
        location = urlparse(resp.headers["Location"])
        assert location.netloc in ("", "localhost")
        assert "evil.example" not in resp.headers["Location"]


def test_row_reparse_without_a_job_id_still_returns_to_the_resume_page(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The résumé-detail form carries no job_id: its redirect is unchanged."""
    dom.install(monkeypatch)
    resume_id = uuid4()
    monkeypatch.setattr(api_client, "reparse_resume", MagicMock(return_value={}))
    resp = _row_post(client, resume_id)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/resumes/{resume_id}")
