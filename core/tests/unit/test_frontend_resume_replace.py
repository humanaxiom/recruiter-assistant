"""RED — the browser half of Replace (S5): a writer swaps a résumé's file and
keeps the record.

PO decision 2026-12-07 (docs/handover/DECISION-LOG.md section 3, last row).

Pinned interface (the coder implements exactly this):

* ``api_client.replace_resume(resume_id, file, *, consent_acknowledged,
  cover_letter_text=None, cover_letter_file=None, client=None)`` where ``file``
  and ``cover_letter_file`` are ``(filename, content, content_type)`` tuples.
  Multipart ``POST /resumes/{id}/replace``: part ``file``, form field
  ``consent_acknowledged`` (``"true"``/``"false"``), optional part
  ``cover_letter_file``, optional field ``cover_letter_text``. 409 -> ``Conflict``,
  other 4xx -> ``BadRequest``, 404 -> ``NotFound``, 5xx -> ``BackendUnavailable``.
* Flask endpoint ``resume_replace``, ``POST /resumes/<uuid:resume_id>/replace``,
  guarded by the ORDINARY page-token hook (never in
  ``_CSRF_HOOK_EXEMPT_ENDPOINTS``).
* ``resume_detail.html``: a Replace card for writers on a non-withdrawn,
  non-in-flight (``parsed``/``failed``) résumé. It holds ONE form: ``method=post``,
  ``enctype="multipart/form-data"``, ``action`` = the replace URL, hidden
  ``csrf_token`` = the PAGE token (never a one-shot), ``<input type=file
  name=file required>``, ``<input type=checkbox name=consent_acknowledged
  value=true required>``, optional ``<input type=file name=cover_letter_file>``
  and ``<textarea name=cover_letter_text>``, and a submit button whose text
  contains "Replace". The card must not say "re-upload" (an existing test
  forbids that wording in this template).
* Messages: no consent -> 400 re-render with ``<p class="error">`` "You must
  confirm the candidate consented to this processing."; no file -> 400 re-render
  "Select a résumé file to replace this one with."; API 409 -> 409 re-render with
  the API's reason; other API 4xx -> 400 re-render with the API's reason; 403 ->
  403; 404 -> 404; backend down -> 503; success -> 302 to ``/resumes/<id>`` and
  the flash "Résumé file replaced; it is being re-parsed."

Every résumé context is built from ``ResumeOut`` via ``model_dump(mode="json")``.
"""

from __future__ import annotations

import datetime as dt
import io
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest

from frontend import api_client, csrf
from frontend import app as frontend_app_module
from frontend.app import _CSRF_HOOK_EXEMPT_ENDPOINTS, app
from src.schemas.resumes import CandidateInfo, ResumeOut, ResumeParsed, ResumeStatus
from src.settings import Settings
from tests.unit import job_page_v2_dom as dom

_NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)
_FLASH = "Résumé file replaced; it is being re-parsed."
_CONSENT_ERROR = "You must confirm the candidate consented to this processing."
_NO_FILE_ERROR = "Select a résumé file to replace this one with."
_NEW_BYTES = b"Testy McTestface\nBackend engineer.\n"


@pytest.fixture
def client(csrf_client: Any) -> Any:
    return csrf_client


def _resume_ctx(
    resume_id: UUID | None = None,
    *,
    status: ResumeStatus = "parsed",
    withdrawn_at: dt.datetime | None = None,
) -> dict[str, Any]:
    parsed = ResumeParsed(degraded=False) if status == "parsed" else None
    resume = ResumeOut(
        id=resume_id or uuid4(),
        job_id=uuid4(),
        original_filename="resume.pdf",
        mime_type="application/pdf",
        file_size_bytes=1234,
        sha256="a" * 64,
        candidate=CandidateInfo(name=None, email=None, phone=None, location=None),
        candidate_email_hash=None,
        parsed=parsed,
        status=status,
        uploaded_by="api",
        uploaded_at=_NOW,
        parsed_at=_NOW if status == "parsed" else None,
        failure_reason=("LLMUnavailableError: down" if status == "failed" else None),
        consent_acknowledged=True,
        blinded=False,
        withdrawn_at=withdrawn_at,
    )
    return resume.model_dump(mode="json")


def _client_with(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")


def _form_data(
    *,
    consent: bool = True,
    with_file: bool = True,
    cover_text: str | None = None,
    cover_file: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if consent:
        data["consent_acknowledged"] = "true"
    if with_file:
        data["file"] = (io.BytesIO(_NEW_BYTES), "new-cv.txt")
    if cover_text is not None:
        data["cover_letter_text"] = cover_text
    if cover_file:
        data["cover_letter_file"] = (io.BytesIO(b"Dear team,\n"), "cover.txt")
    return data


def _post(client: Any, resume_id: UUID, **kw: Any) -> Any:
    return client.post(
        f"/resumes/{resume_id}/replace",
        data=_form_data(**kw),
        content_type="multipart/form-data",
    )


def _stub_get(monkeypatch: pytest.MonkeyPatch, **ctx_kw: Any) -> None:
    monkeypatch.setattr(
        api_client, "get_resume", lambda rid, **kw: _resume_ctx(rid, **ctx_kw)
    )


def _enable_cas_session(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    settings = Settings(cas_enabled=True)
    monkeypatch.setattr(frontend_app_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_client,
        "get_cas_user",
        MagicMock(
            return_value={
                "authenticated": True,
                "username": "jordan",
                "cas_enabled": True,
                "role": role,
            }
        ),
    )


# ── api_client.replace_resume ─────────────────────────────────────────────


def _capture(status: int = 202, body: Any = None) -> tuple[Any, dict[str, Any]]:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["ctype"] = request.headers.get("content-type", "")
        seen["body"] = request.read()
        return httpx.Response(status, json=body if body is not None else {})

    return handler, seen


def test_replace_resume_posts_multipart_to_the_replace_route() -> None:
    rid = uuid4()
    handler, seen = _capture(body={"id": str(rid), "status": "queued"})
    out = api_client.replace_resume(
        rid,
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=True,
        client=_client_with(handler),
    )
    assert seen["method"] == "POST"
    assert seen["path"] == f"/resumes/{rid}/replace"
    assert seen["ctype"].startswith("multipart/form-data")
    assert out == {"id": str(rid), "status": "queued"}


def test_replace_resume_sends_the_file_part_and_the_consent_field() -> None:
    handler, seen = _capture()
    api_client.replace_resume(
        uuid4(),
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=True,
        client=_client_with(handler),
    )
    body: bytes = seen["body"]
    assert b'name="file"; filename="new-cv.txt"' in body
    assert _NEW_BYTES in body
    assert b'name="consent_acknowledged"' in body
    assert b"\r\n\r\ntrue\r\n" in body


def test_replace_resume_sends_false_when_consent_is_false() -> None:
    handler, seen = _capture()
    api_client.replace_resume(
        uuid4(),
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=False,
        client=_client_with(handler),
    )
    assert b"\r\n\r\nfalse\r\n" in seen["body"]


def test_replace_resume_omits_the_cover_parts_when_none_given() -> None:
    handler, seen = _capture()
    api_client.replace_resume(
        uuid4(),
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=True,
        client=_client_with(handler),
    )
    assert b"cover_letter_file" not in seen["body"]
    assert b"cover_letter_text" not in seen["body"]


def test_replace_resume_forwards_a_cover_file_and_cover_text() -> None:
    handler, seen = _capture()
    api_client.replace_resume(
        uuid4(),
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=True,
        cover_letter_file=("cover.txt", b"Dear team,\n", "text/plain"),
        client=_client_with(handler),
    )
    assert b'name="cover_letter_file"; filename="cover.txt"' in seen["body"]

    handler2, seen2 = _capture()
    api_client.replace_resume(
        uuid4(),
        ("new-cv.txt", _NEW_BYTES, "text/plain"),
        consent_acknowledged=True,
        cover_letter_text="Dear team, hello.",
        client=_client_with(handler2),
    )
    assert b'name="cover_letter_text"' in seen2["body"]
    assert b"Dear team, hello." in seen2["body"]


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (409, api_client.Conflict),
        (422, api_client.BadRequest),
        (413, api_client.BadRequest),
        (404, api_client.NotFound),
        (503, api_client.BackendUnavailable),
    ],
)
def test_replace_resume_maps_error_statuses(status: int, exc: type[Exception]) -> None:
    handler, _ = _capture(status, {"detail": "nope"})
    with pytest.raises(exc):
        api_client.replace_resume(
            uuid4(),
            ("new-cv.txt", _NEW_BYTES, "text/plain"),
            consent_acknowledged=True,
            client=_client_with(handler),
        )


# ── POST /resumes/<id>/replace (the Flask BFF route) ──────────────────────


def test_success_redirects_to_the_resume_page(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    called: dict[str, Any] = {}

    def fake(resume_id: UUID, file: Any, **kw: Any) -> dict[str, str]:
        called["resume_id"] = resume_id
        called["file"] = file
        called["kw"] = kw
        return {"id": str(resume_id), "status": "queued"}

    monkeypatch.setattr(api_client, "replace_resume", fake)
    resp = _post(client, rid)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/resumes/{rid}")
    assert called["resume_id"] == rid
    assert called["file"][0] == "new-cv.txt"
    assert called["file"][1] == _NEW_BYTES
    assert isinstance(called["file"][2], str) and called["file"][2]
    assert called["kw"]["consent_acknowledged"] is True


def test_success_flashes_the_replaced_message(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    monkeypatch.setattr(
        api_client,
        "replace_resume",
        lambda resume_id, file, **kw: {"id": str(resume_id), "status": "queued"},
    )
    _stub_get(monkeypatch, status="uploaded")
    resp = _post(client, rid)
    assert resp.status_code == 302
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert _FLASH in page


def test_cover_text_and_cover_file_are_forwarded(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def fake(resume_id: UUID, file: Any, **kw: Any) -> dict[str, str]:
        seen.append(kw)
        return {"id": str(resume_id), "status": "queued"}

    monkeypatch.setattr(api_client, "replace_resume", fake)
    _post(client, uuid4(), cover_text="Dear team, hello.")
    _post(client, uuid4(), cover_file=True)
    assert seen[0]["cover_letter_text"] == "Dear team, hello."
    assert seen[0].get("cover_letter_file") is None
    cover = seen[1]["cover_letter_file"]
    assert cover[0] == "cover.txt" and cover[1] == b"Dear team,\n"
    assert not seen[1].get("cover_letter_text")


def test_unchecked_consent_shows_a_visible_error_and_never_calls_the_api(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = MagicMock()
    monkeypatch.setattr(api_client, "replace_resume", spy)
    _stub_get(monkeypatch)
    resp = _post(client, uuid4(), consent=False)
    assert resp.status_code == 400
    html = resp.get_data(as_text=True)
    error = dom.parse(html).find("p", {"class": "error"})
    assert error is not None
    assert _CONSENT_ERROR in error.text()
    spy.assert_not_called()


def test_a_wrong_consent_value_is_treated_as_unchecked(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = MagicMock()
    monkeypatch.setattr(api_client, "replace_resume", spy)
    _stub_get(monkeypatch)
    data = _form_data()
    data["consent_acknowledged"] = "on"
    resp = client.post(
        f"/resumes/{uuid4()}/replace", data=data, content_type="multipart/form-data"
    )
    assert resp.status_code == 400
    spy.assert_not_called()


def test_no_file_shows_a_visible_error_and_never_calls_the_api(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = MagicMock()
    monkeypatch.setattr(api_client, "replace_resume", spy)
    _stub_get(monkeypatch)
    resp = _post(client, uuid4(), with_file=False)
    assert resp.status_code == 400
    error = dom.parse(resp.get_data(as_text=True)).find("p", {"class": "error"})
    assert error is not None
    assert _NO_FILE_ERROR in error.text()
    spy.assert_not_called()


def test_an_api_conflict_is_a_409_with_the_reason_visible(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "this file is already uploaded for this job"

    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.Conflict(reason, status_code=409, detail={"detail": reason})

    monkeypatch.setattr(api_client, "replace_resume", fake)
    _stub_get(monkeypatch)
    resp = _post(client, uuid4())
    assert resp.status_code == 409
    error = dom.parse(resp.get_data(as_text=True)).find("p", {"class": "error"})
    assert error is not None
    assert reason in error.text()


@pytest.mark.parametrize("status", [400, 413, 422])
def test_an_api_4xx_is_a_400_with_the_reason_visible(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    reason = "file is empty"

    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.BadRequest(
            reason, status_code=status, detail={"detail": reason}
        )

    monkeypatch.setattr(api_client, "replace_resume", fake)
    _stub_get(monkeypatch)
    resp = _post(client, uuid4())
    assert resp.status_code == 400
    error = dom.parse(resp.get_data(as_text=True)).find("p", {"class": "error"})
    assert error is not None
    assert reason in error.text()


def test_an_api_403_is_a_403(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.BadRequest("forbidden", status_code=403, detail="forbidden")

    monkeypatch.setattr(api_client, "replace_resume", fake)
    assert _post(client, uuid4()).status_code == 403


def test_an_api_404_is_a_404(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.NotFound("no such resume")

    monkeypatch.setattr(api_client, "replace_resume", fake)
    assert _post(client, uuid4()).status_code == 404


def test_a_backend_outage_is_the_shared_unavailable_page(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.BackendUnavailable("down")

    monkeypatch.setattr(api_client, "replace_resume", fake)
    assert _post(client, uuid4()).status_code == 503


def test_conflict_then_404_on_the_refetch_is_a_404_not_a_500(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(resume_id: UUID, file: Any, **kw: Any) -> Any:
        raise api_client.Conflict("x", status_code=409, detail={"detail": "x"})

    def gone(rid: UUID, **kw: Any) -> Any:
        raise api_client.NotFound("gone")

    monkeypatch.setattr(api_client, "replace_resume", fake)
    monkeypatch.setattr(api_client, "get_resume", gone)
    assert _post(client, uuid4()).status_code == 404


def test_a_request_with_no_page_token_is_403() -> None:
    app.config.update(TESTING=True)
    resp = app.test_client().post(
        f"/resumes/{uuid4()}/replace",
        data=_form_data(),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 403


def test_the_route_is_not_csrf_exempt() -> None:
    assert "resume_replace" not in _CSRF_HOOK_EXEMPT_ENDPOINTS


# ── the Replace card on resume_detail.html ────────────────────────────────


def _replace_forms(html: str, rid: UUID) -> list[dom.Node]:
    return dom.forms_posting_to(dom.parse(html), f"/resumes/{rid}/replace")


@pytest.mark.parametrize("status", ["parsed", "failed"])
def test_the_card_renders_for_a_writer_on_a_settled_resume(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: ResumeStatus
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch, status=status)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    assert len(_replace_forms(html, rid)) == 1


def test_the_form_is_multipart_and_carries_the_page_token(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    (form,) = _replace_forms(html, rid)
    assert (form.get("enctype") or "").lower() == "multipart/form-data"
    token = dom.hidden_inputs(form).get("csrf_token")
    assert token
    with client.session_transaction() as session:
        assert token == session[csrf.PAGE_SESSION_KEY], "must be the PAGE token"


def test_the_form_has_the_file_consent_and_cover_inputs(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    (form,) = _replace_forms(html, rid)

    file_in = form.find("input", {"type": "file", "name": "file"})
    assert file_in is not None and "required" in file_in.attrs
    consent = form.find("input", {"type": "checkbox", "name": "consent_acknowledged"})
    assert consent is not None
    assert consent.get("value") == "true"
    assert "required" in consent.attrs
    assert form.find("input", {"type": "file", "name": "cover_letter_file"})
    assert form.find("textarea", {"name": "cover_letter_text"})
    button = form.find("button", {"type": "submit"})
    assert button is not None and "Replace" in button.text()


def test_the_card_never_says_re_upload(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    assert "re-upload" not in html.lower()


@pytest.mark.parametrize("status", ["uploaded", "parsing"])
def test_the_card_is_hidden_while_a_parse_is_in_flight(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: ResumeStatus
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch, status=status)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    assert _replace_forms(html, rid) == []


@pytest.mark.parametrize("status", ["parsed", "failed"])
def test_the_card_is_hidden_for_a_withdrawn_resume(
    client: Any, monkeypatch: pytest.MonkeyPatch, status: ResumeStatus
) -> None:
    rid = uuid4()
    _stub_get(monkeypatch, status=status, withdrawn_at=_NOW)
    html = client.get(f"/resumes/{rid}").get_data(as_text=True)
    assert _replace_forms(html, rid) == []


def test_the_card_is_hidden_for_a_non_writer_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.config.update(TESTING=True)
    plain = app.test_client()
    _enable_cas_session(monkeypatch, "hiring_manager")
    rid = uuid4()
    _stub_get(monkeypatch)
    html = plain.get(
        f"/resumes/{rid}", headers={"Cookie": "ra_session=tok-live"}
    ).get_data(as_text=True)
    assert _replace_forms(html, rid) == []
    assert f"/resumes/{rid}/replace" not in html
