"""Flask frontend — Phase 7 read-only viewer.

Talks to the FastAPI backend over HTTP via ``frontend.api_client``. Every
route renders server-side only (Jinja2 templates, no client-side JS that
re-fetches raw/reveal endpoints) — the redaction boundary established by the
backend (ADR-011/012: résumés and shortlist entries are redacted server-side
before ever leaving the FastAPI process) is enforced HERE too, at the second
hop: this module never forwards a browser-supplied ``?reveal=`` query string
to the backend, and the shortlist list/detail routes never pass a ``reveal``
kwarg to ``api_client`` at all (mirroring ``shortlist_service`` itself taking
no such parameter).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass
from typing import Any, get_args
from urllib.parse import urlencode
from uuid import UUID

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from pydantic import ValidationError
from sfu_telemetry.flask_ext import instrument_flask
from werkzeug.middleware.proxy_fix import ProxyFix

from frontend import api_client, csrf
from src.campus import CAMPUS_CODES
from src.schemas.jobs import EmploymentType, Seniority
from src.schemas.matching import ShortlistEntry
from src.services.cas_origin import is_loopback_host
from src.services.explanation import ShortlistExplanation, shortlist_entry_explanation
from src.settings import Settings, get_settings, validate_startup_session_secret

logger = logging.getLogger(__name__)

# The known ShortlistEntry field names, computed once at import time. Any key
# on the raw dict from ``api_client.get_shortlist_entry`` that is NOT one of
# these is dropped before validation.
#
# WHAT THIS IS FOR: ROBUSTNESS, not PII control. ``ShortlistEntry`` is
# ``extra="forbid"``, so the day the backend adds a field to the shortlist
# payload, an unfiltered ``model_validate`` would start raising and the
# explanation panel would silently vanish from every entry page until the
# frontend caught up. Dropping unknown keys first means a forward-compatible
# payload still renders.
#
# WHAT IT IS NOT: it is NOT the redaction boundary. That is enforced
# server-side by ``shortlist_service._row_to_blind_entry`` BEFORE the DTO is
# ever built (ADR-006 §4/ADR-011/012) -- this hop is downstream of it and
# cannot un-leak anything the backend already sent. The reason a stray
# ``candidate`` blob cannot reach the template is not this whitelist, it is
# that the template is handed the VALIDATED DTO (below), which structurally
# has no field to carry one.
_SHORTLIST_ENTRY_FIELDS = frozenset(ShortlistEntry.model_fields)


@dataclass(frozen=True)
class _EntryHeader:
    """The bare identity block (rank / label / final score / résumé link) for
    an entry payload that FAILED ``ShortlistEntry`` validation.

    The template renders the same four attribute names off either this or a
    real ``ShortlistEntry``, so the degraded page stays identical to the
    pre-slice stub without the template ever touching a raw dict. Every field
    is defensively coerced -- a malformed payload is exactly the case this
    exists for, so it must not itself raise."""

    rank: int | None
    display_label: str | None
    score_final: float | None
    resume_id: UUID | None


def _entry_header(raw: dict[str, Any]) -> _EntryHeader:
    rank = raw.get("rank")
    label = raw.get("display_label")
    score = raw.get("score_final")
    raw_resume_id = raw.get("resume_id")
    resume_id: UUID | None = None
    if raw_resume_id is not None:
        try:
            resume_id = UUID(str(raw_resume_id))
        except (ValueError, TypeError):
            resume_id = None
    # bool is a subclass of int/float here, and "True" is not a rank.
    score_final: float | None = None
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        score_final = float(score)
    return _EntryHeader(
        rank=rank if isinstance(rank, int) and not isinstance(rank, bool) else None,
        display_label=label if isinstance(label, str) else None,
        score_final=score_final,
        resume_id=resume_id,
    )


# The backend caps résumé uploads at ~10 MB/file and up to 20 files per
# request (`src.api.routes.resumes`), plus the (much smaller) JD-extract
# upload. This is a defensive total-body cap so an oversized multipart
# request is rejected by Werkzeug with 413 BEFORE it is buffered into Flask
# process memory, rather than after the backend's own per-file/file-count
# limits have a chance to run.
MAX_UPLOAD_BYTES = 210 * 1024 * 1024  # 20 files * 10 MB + headroom


def _install_proxy_fix(flask_app: Flask, settings: Settings) -> None:
    """fix/serve-behind-tls-proxy — the app is served at https://sfuai.ca
    behind an nginx TLS-terminating reverse proxy, so the raw WSGI request
    Flask sees is always ``http://`` on the proxy's internal hop and the
    upstream's own hostname, not the browser's. ``frontend.csrf.same_origin``
    compares the browser's ``Origin``/``Referer`` against ``request.host_url``
    (~csrf.py line 304), so left alone every real POST behind the proxy would
    403 as a same-origin mismatch.

    ``ProxyFix`` fixes that by rewriting the WSGI environ from
    ``X-Forwarded-Proto``/``X-Forwarded-Host`` — but only do that when we KNOW
    the value in those headers was SET (not appended/forwarded) by a proxy we
    control, never a value a client could inject directly. That is exactly
    what ``settings.trust_proxy_headers`` (default OFF) gates: off, this is a
    no-op and ``wsgi_app`` is untouched; on, it is wrapped with
    ``x_for=x_proto=x_host=settings.proxy_hops`` (nginx alone = 1 hop) and
    ``x_prefix=0`` (we do not run behind a URL sub-path).

    ``x_port`` is deliberately left at ``0`` (never ``hops``): nginx sends
    ``X-Forwarded-Port: 443`` (its own TLS listener), while the browser's
    real, bookmarked URL is ``https://sfuai.ca:8000`` — trusting that header
    would rewrite ``request.host_url`` to ``sfuai.ca:443`` and 403 every real
    POST as a same-origin mismatch.
    """
    if not settings.trust_proxy_headers:
        return
    hops = settings.proxy_hops
    flask_app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
        flask_app.wsgi_app,
        x_for=hops,
        x_proto=hops,
        x_host=hops,
        x_prefix=0,
    )


def _configure_session_cookie(flask_app: Flask, settings: Settings) -> None:
    """Flask's OWN signed-session cookie (``flask.session`` — used by the CAS
    login flow's ``next``/flash state, distinct from the ``ra_session`` API
    cookie `auth.py` already sets with ``secure=settings.session_cookie_secure``)
    must follow the same setting, or it would leak the session cookie over
    plain HTTP even when the API cookie correctly requires TLS.

    Browsers treat ``localhost`` as a trustworthy origin (the "potentially
    trustworthy origin" carve-out in the Secure-cookie spec), so
    ``SESSION_COOKIE_SECURE=True`` still lets a cookie be set and read over
    plain ``http://localhost`` in local dev. It does NOT extend to a bare LAN
    IP — that is a normal insecure origin, and a Secure cookie set there is
    silently dropped by the browser. Only
    ``localhost``/loopback and real TLS origins (``https://sfuai.ca``) work.
    """
    flask_app.config["SESSION_COOKIE_SECURE"] = bool(settings.session_cookie_secure)
    # security audit 2026-09-15 (L2) — SAMESITE was never wired through at
    # all, so Flask's own session cookie kept Werkzeug's default regardless
    # of `settings.session_cookie_samesite`. Flask expects the werkzeug-cased
    # value ("Lax"/"Strict"/"None"), not the lowercase settings value.
    flask_app.config["SESSION_COOKIE_SAMESITE"] = (
        settings.session_cookie_samesite.capitalize()
    )


_settings = get_settings()
app = Flask(__name__)
# ROADMAP open item 1 — refuse to serve a real deployment with a forgeable
# session cookie. Checked BEFORE the key is installed, at import time, so a
# misconfigured deployment fails on startup rather than on whichever user
# happens to log in first. Scoped to CAS-enabled deployments, so local dev on
# the default keeps booting (see the validator's docstring).
validate_startup_session_secret(_settings)
app.secret_key = _settings.flask_secret_key
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
_install_proxy_fix(app, _settings)
_configure_session_cookie(app, _settings)
# ADR-048: one SERVER span per browser request, named by the URL RULE (never
# the raw path), with X-Request-ID on the response. Only registers request
# hooks; logging/exporter setup happens in ``frontend.wsgi`` at process start.
instrument_flask(app)
API = _settings.api_base_url


# Routes reachable with no CAS session even when `cas_enabled=True` — just
# the liveness probe, so orchestration/health-checks never need a session.
_CAS_GATE_EXEMPT_PATHS = frozenset({"/health"})


def _cas_api_base(settings: Settings) -> str:
    """The browser-reachable API origin for THIS page's origin
    (fix/cas-local-origin): the localhost one when the page was served on a
    loopback host and it is configured, else the static public one."""
    if settings.cas_local_service_base_url and is_loopback_host(request.host):
        return settings.cas_local_service_base_url.rstrip("/")
    return settings.cas_service_base_url.rstrip("/")


@app.before_request
def _cas_auth_gate() -> Any:
    """FU-5 slice 11 (ADR-019 §10/§3/§10b) — gate unauthenticated browser
    access when CAS is enabled.

    Reads settings via a FRESH :func:`get_settings` call every request (never
    the frozen ``_settings`` captured once at import time below) so tests —
    and a real config reload — can flip ``cas_enabled`` without restarting the
    process. ``cas_enabled=False`` is an unconditional passthrough (dev mode,
    §10b) with NO call to the backend at all.

    When enabled, delegates the actual session check to the backend's own
    ``GET /auth/cas/user`` (never 401s) via :func:`api_client.get_cas_user` —
    this hook holds no session-validity logic of its own, it only acts on the
    backend's answer. A backend that cannot be reached fails CLOSED (503),
    never silently lets the request through as if it were authenticated.
    """
    settings = get_settings()
    if not settings.cas_enabled:
        return None
    if request.path in _CAS_GATE_EXEMPT_PATHS:
        return None
    try:
        status = api_client.get_cas_user()
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    g.cas_user = status
    if status.get("authenticated"):
        if status.get("role") is None:
            return render_template("pending_access.html"), 200
        return None
    login_url = f"{_cas_api_base(settings)}/auth/cas/login?" + urlencode(
        {"next": request.path}
    )
    return redirect(login_url)


#: Endpoints the CSRF hook below does NOT guard, because each already carries a
#: STRICTLY STRONGER control of its own: FU-4/D4's per-résumé, per-action
#: ONE-SHOT token (``csrf.verify_and_consume``), checked inside the view before
#: any backend call. They are exempt rather than double-guarded — stacking the
#: session-wide page token on top would mean rendering two tokens into one form
#: for no security gain, and would weaken nothing but clarity.
#:
#: This mirrors ADR-033's exemption discipline (``PATCH /users/{id}/role`` is
#: exempt from ``require_session_role`` because ``_require_admin_session`` is
#: already narrower). Like that one, the set is ASSERTED by a test
#: (``test_frontend_csrf_write_route_enforcement.py``), because an exemption
#: list is the natural place for a control like this to rot: adding an endpoint
#: here is a one-line change that silently disables the guard for it.
#:
#: An exemption is not a downgrade: the same test file proves a page token does
#: NOT open a reveal, so these routes accept only their own one-shot tokens.
_CSRF_HOOK_EXEMPT_ENDPOINTS = frozenset(
    {
        "resume_reveal",
        "resume_withdraw",
        "resume_reinstate",
        # SPONSOR 2026-09-02 §O2. Exempt for the SAME reason as the three above
        # and no other: it carries a per-résumé, per-action, ONE-SHOT token
        # (action="work_auth"), which is strictly stronger than the
        # session-wide reusable page token this hook checks. Double-guarding it
        # would buy nothing; accepting the page token INSTEAD would be a
        # downgrade, which test_exempt_routes_still_reject_a_page_token pins.
        "resume_work_authorization",
        # SPONSOR §O4 -- same reason as the three above: its own per-résumé
        # one-shot token (action="document"), strictly stronger than the
        # session-wide page token this hook checks.
        "resume_document",
        # The job's résumé export ZIP: same rule as resume_document -- its own
        # one-shot token (action="export") bound to the export id, because the
        # archive discloses every candidate at once.
        "export_download",
    }
)

_STATE_CHANGING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


@app.before_request
def _csrf_gate() -> Any:
    """Phase 1.3 (ROADMAP A1 step (iv)) — anti-forgery on EVERY state-changing
    browser route, enforced centrally and fail-closed.

    **Why a hook and not a per-route decorator.** FU-4/D4 built a sound
    anti-forgery control and wired it to three routes; the other nine POST
    routes were never guarded, including ``admin_set_user_role`` (privilege
    escalation: a forged auto-submit from an admin's browser promotes an
    attacker's account) and ``blind_review`` (the same un-blinding flip the
    ADR-034 exploit used, reached here through a real recruiter's session
    instead of through no session at all). Opt-in protection is the ROADMAP A7
    defect shape — an invariant with nothing enforcing it — so this is opt-OUT:
    a new POST route is protected the moment it is added, and removing that
    protection requires an explicit, tested entry in
    :data:`_CSRF_HOOK_EXEMPT_ENDPOINTS`.

    **ADR-034 made this more important, not less.** Every backend write now
    demands a real CAS session, so the session cookie the browser attaches to a
    forged cross-site request is exactly what makes the forgery succeed. Flask
    still cannot tell a forged auto-submit from a genuine click on its own: the
    browser sends no credential of its own to the Flask hop, and Flask attaches
    its OWN server-held API key on the outbound leg (``api_client
    .build_client``).

    Rejects with 403 BEFORE the view runs, so a forgery can never reach the
    backend and cause the effect it intends. Runs after ``_cas_auth_gate``
    (registration order), so an unauthenticated browser is still redirected to
    login rather than shown a bare 403.
    """
    if request.method not in _STATE_CHANGING_METHODS:
        return None
    if request.endpoint in _CSRF_HOOK_EXEMPT_ENDPOINTS:
        return None
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_page_token(csrf.token_from_request(request)):
        abort(403)
    return None


_WRITER_ROLES = ("admin", "recruiter")

# Who may RECORD a human decision. Wider than ``_WRITER_ROLES`` on purpose: an
# assigned hiring manager decides on candidates but may not write elsewhere.
# Compensating UX control only -- the backend gate is the real boundary.
_DECIDER_ROLES = ("admin", "recruiter", "hiring_manager")


def _is_writer_session() -> bool:
    """Item 2/5 — the same compensating-UX-control check
    ``inject_current_user`` uses for ``is_writer``, factored out so
    ``_render_job_detail`` can decide (in Python, before rendering) whether
    to fetch assignee/hiring-manager data at all. NOT the authorization
    boundary — the backend gate is; this only avoids a fetch a non-writer's
    render would throw away."""
    current_user = getattr(g, "cas_user", None)
    return current_user is None or current_user.get("role") in _WRITER_ROLES


@app.template_filter("day")
def _day(value: Any) -> str:
    """Render a timestamp as ``YYYY-MM-DD``, whatever shape it arrives in.

    **This exists because of a production 500 on 2026-09-03.** The jobs list's
    new Updated column called ``job.updated_at.strftime(...)`` and every job
    page died with ``'str object' has no attribute 'strftime'``. The frontend
    is a BFF: it reads JSON over HTTP, so a timestamp is always a **string**
    here, never a ``datetime``. Tests that assert on template source text
    cannot see that, and a hand-written fixture dict is exactly where somebody
    types a ``datetime`` that the real API can never send.

    So this takes both, plus ``None`` and the empty string, and — deliberately
    — **never raises**. A filter that can throw turns one unparseable cell into
    a blank page; an odd-looking date does not. The cell is informational and
    the list is not.
    """
    if value is None or value == "":
        return "—"
    if isinstance(value, (dt.datetime, dt.date)):
        return value.strftime("%Y-%m-%d")
    text = str(value)
    try:
        # ``Z`` is valid ISO-8601 and is what some producers emit;
        # ``fromisoformat`` only learned it in 3.11+, so normalise anyway.
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).strftime(
            "%Y-%m-%d"
        )
    except ValueError:
        return text


@app.context_processor
def inject_current_user() -> dict[str, Any]:
    """Injects the header auth widget's context into every template render.

    ``current_user`` is the ``g.cas_user`` status dict stashed by
    ``_cas_auth_gate`` above (reused, never re-fetched) — ``None`` when CAS is
    disabled (dev mode, no gate call at all). ``logout_url``/``login_url`` are
    built from a FRESH :func:`get_settings` call, mirroring the gate's own
    settings-reload discipline.

    ``is_writer`` (security finding fix/auth-boundary-fails-open, F4,
    defence in depth): every backend write route now 403s a CAS session
    whose role is not ``admin``/``recruiter`` (ADR-033 + this fix's
    ``require_session_role`` reversal) — this mirrors that same allowed set
    so templates can hide a write control for a session that could only ever
    see a 403 anyway. ``current_user is None`` (CAS disabled — the
    dev-anonymous sentinel is admin-equivalent) is a writer. This is NOT the
    actual authorization boundary (the backend gate is); it is a compensating
    UX control only.
    """
    settings = get_settings()
    base = _cas_api_base(settings)
    current_user = getattr(g, "cas_user", None)
    is_writer = _is_writer_session()
    return {
        "current_user": current_user,
        "is_writer": is_writer,
        "is_decider": current_user is None
        or current_user.get("role") in _DECIDER_ROLES,
        # ADR-046 -- only an admin SESSION can trigger the Taleo sync, so only an
        # admin sees the control. Same compensating-UX-control caveat as
        # ``is_writer`` above: the backend gate is the real boundary, this just
        # avoids showing a button that would 403.
        "is_admin": current_user is None or current_user.get("role") == "admin",
        "logout_url": f"{base}/auth/cas/logout",
        "login_url": f"{base}/auth/cas/login?next=/",
        # Phase 1.3: minted here rather than per-route so EVERY render carries
        # it — a template that grows a new form cannot forget to ask for one,
        # and `issue_page_token` is idempotent, so this costs one session read
        # on all but the first render of a session.
        "csrf_page_token": csrf.issue_page_token(),
        # SPONSOR 2026-09-03 — the three SFU campuses, for the Location
        # datalist. Injected globally, not passed per route, for the same
        # reason as the CSRF token above: `index.html` renders from three
        # different routes and `job_detail.html` from two, and a template
        # referencing a name one of them forgot to pass renders a silent
        # Jinja Undefined — which is exactly how three columns on the jobs
        # list stayed blank for months. Sourced from `src.campus`, so the
        # form and the canonicaliser cannot disagree about what a campus is.
        "campuses": list(CAMPUS_CODES),
        "campus_codes": CAMPUS_CODES,
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _unavailable(exc: api_client.BackendUnavailable) -> Any:
    return render_template("error.html"), 503


_ASSIGNABLE_ROLES = ("admin", "recruiter", "hiring_manager", "auditor")


def _require_admin_page() -> None:
    """user-admin-roles slice 7 — the admin-only gate shared by the
    ``/admin/users`` GET/POST routes, mirroring the backend's own
    ``_require_admin_session`` (``src/api/routes/users.py``).

    ``cas_enabled=False`` (dev mode): unconditional passthrough, with NO call
    to ``api_client.get_cas_user`` — dev-anonymous IS the backend's own
    synthetic admin sentinel, so the page is always reachable in dev mode
    (mirrors ``index()``'s "only call ``get_cas_user`` when ``cas_enabled``"
    discipline).

    ``cas_enabled=True``: reuses the status ``_cas_auth_gate`` already
    stashed on ``flask.g.cas_user`` for THIS request — never re-fetched.
    A ``role`` other than ``"admin"`` aborts 403 before any
    ``list_users``/``set_user_role`` call. A ``role=None`` session never
    reaches here at all: ``_cas_auth_gate`` already intercepts it with
    ``pending_access.html`` before this route's body ever runs.
    """
    settings = get_settings()
    if not settings.cas_enabled:
        return None
    cas_status = getattr(g, "cas_user", None) or {}
    if cas_status.get("role") != "admin":
        abort(403)
    return None


#: The roles the audit-log viewer serves, matching the backend's own
#: ``_AUDIT_READERS`` on ``GET /audit/log``. Admin is included because an
#: administrator investigating a report should not have to be re-roled to see
#: the record they are being asked about.
_AUDIT_PAGE_ROLES = ("admin", "auditor")

#: One page of audit rows. Well inside the backend's ``le=500`` bound.
_AUDIT_PAGE_SIZE = 100

#: The ``action`` values ``record_audit`` writes today, offered as a filter.
#: A value NOT in this list is still accepted and forwarded — the list is a
#: convenience for the reader, never a whitelist that could silently hide a
#: newly-added action from an auditor.
_AUDIT_ACTIONS = (
    "reveal",
    "reveal_audit_detail",
    "withdraw_resume",
    "reinstate_resume",
    "role_changed",
    "assign_job",
    "unassign_job",
)

#: The marker the BACKEND substitutes for a value it will not disclose
#: (``audit_service.WITHHELD``). The page compares against it to decide where to
#: offer the audited-reveal control — it is a rendering cue, never a second
#: implementation of the disclosure rule, which lives only in the backend.
_AUDIT_WITHHELD_MARKER = "<withheld>"


def _require_audit_page() -> None:
    """Phase 1.4 / ADR-036 — the admin+auditor gate on the audit-log page.

    Mirrors :func:`_require_admin_page` exactly, one role wider. Like it, this
    is a **compensating UX control, not the authorization boundary**: the
    backend's ``require_session_role(ADMIN, AUDITOR)`` on ``GET /audit/log`` is
    what actually protects the data, and it re-checks the same session this page
    read. Gating here only means a recruiter gets a comprehensible 403 instead
    of an empty page wrapped around a backend refusal.

    ``cas_enabled=False`` (dev mode) is an unconditional passthrough, matching
    ``_require_admin_page``: dev-anonymous IS the backend's synthetic admin
    sentinel, so the page stays reachable with no CAS server.
    """
    settings = get_settings()
    if not settings.cas_enabled:
        return None
    cas_status = getattr(g, "cas_user", None) or {}
    if cas_status.get("role") not in _AUDIT_PAGE_ROLES:
        abort(403)
    return None


_JOB_STATUSES = ("draft", "open", "closed", "archived")


@app.get("/")
def index() -> Any:
    """FU-6/ADR-020 §7 default-view switch: a hiring_manager sees THEIR
    assigned jobs (``GET /my/jobs``) by default; every other role (and the
    CAS-disabled dev-anonymous default) keeps the global ``GET /jobs`` list,
    unchanged.

    Reads a FRESH :func:`get_settings` every request (mirroring
    ``_cas_auth_gate`` above) and calls :func:`api_client.get_cas_user` ONLY
    when ``cas_enabled`` is True — an unconditional call would turn every
    existing CAS-disabled test (which relies on ``get_cas_user`` never being
    called) into a real, unmocked outbound HTTP attempt.
    """
    status = request.args.get("status") or None
    settings = get_settings()
    scoped_view = False
    if settings.cas_enabled:
        cas_status = api_client.get_cas_user()
        scoped_view = cas_status.get("role") == "hiring_manager"
    try:
        if scoped_view:
            jobs = api_client.my_jobs(status=status)
        else:
            jobs = api_client.list_jobs(status=status)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "index.html",
        jobs=jobs,
        statuses=_JOB_STATUSES,
        status_filter=status,
        form={},
        errors=None,
        show_form=False,
        scoped_view=scoped_view,
    )


def _job_create_payload(form: Any) -> dict[str, Any]:
    """Build the ``JobCreate`` dict from the submitted form. Empty optional
    fields collapse to ``None``; the Blind-review checkbox is present in the
    form IFF checked (default checked) — absence means the recruiter opted
    out."""
    min_years_raw = (form.get("min_years") or "").strip()
    min_years: int | None
    try:
        min_years = int(min_years_raw) if min_years_raw else None
    except ValueError:
        min_years = None
    shortlist_top_percent_raw = (form.get("shortlist_top_percent") or "").strip()
    shortlist_top_percent: int
    try:
        shortlist_top_percent = (
            int(shortlist_top_percent_raw) if shortlist_top_percent_raw else 100
        )
    except ValueError:
        shortlist_top_percent = 100
    return {
        "title": (form.get("title") or "").strip(),
        "department": (form.get("department") or "").strip() or None,
        "location": (form.get("location") or "").strip() or None,
        "min_years": min_years,
        "description_raw": form.get("description_raw") or "",
        # SPONSOR 2026-09-02 §I4 -- the hiring manager's own special skills/
        # experience, which "might or might not be in the job posting". Its OWN
        # field, never appended to description_raw: that column is the JD of
        # record and a shortlist that cannot separate "the posting required
        # this" from "the manager asked for this" cannot explain itself.
        # Empty string -> None so an untouched box is "no note given" rather
        # than a note that says nothing -- the distinction the ranking combine
        # reads as "nobody asked".
        "additional_requirements": (form.get("additional_requirements") or "").strip()
        or None,
        "blind_review": "blind_review" in form,
        "shortlist_top_percent": shortlist_top_percent,
    }


@app.post("/jobs/jd-extract")
def jd_extract() -> Any:
    """Proxy a JD upload to the backend extractor and return the extracted
    text as the HTMX swap fragment that prefills the ``#description``
    textarea."""
    upload = request.files.get("file")
    if upload is None:
        abort(400)
    try:
        result = api_client.extract_jd(
            upload.filename or "upload",
            upload.read(),
            upload.content_type or "application/octet-stream",
        )
    except api_client.BadRequest:
        return "Could not extract text from this file.", 200
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return str(result.get("text", ""))


@app.post("/jobs")
def create_job() -> Any:
    payload = _job_create_payload(request.form)
    try:
        job = api_client.create_job(payload)
    except api_client.BadRequest as exc:
        try:
            jobs = api_client.list_jobs()
        except api_client.BackendUnavailable as unavail:
            return _unavailable(unavail)
        return (
            render_template(
                "index.html",
                jobs=jobs,
                statuses=_JOB_STATUSES,
                status_filter=None,
                form=request.form,
                errors=_format_error(exc.detail),
                show_form=True,
            ),
            200,
        )
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("job_detail", job_id=job["id"]))


@app.post("/jobs/bulk")
def bulk_create_jobs() -> Any:
    """Bulk-JD upload: many JD files (or a ``.zip``) plus an optional CSV
    metadata manifest, forwarded to the backend which creates ONE draft job per
    file. Renders a created/duplicate/failed summary with a link back to the
    jobs list. The ``.zip`` is expanded SERVER-side by the backend — we only
    forward the raw parts, never expand here."""
    uploads = request.files.getlist("files")
    files: list[tuple[str, bytes, str]] = [
        (
            upload.filename or "upload",
            upload.read(),
            upload.content_type or "application/octet-stream",
        )
        for upload in uploads
        if upload.filename
    ]
    manifest_upload = request.files.get("manifest")
    manifest: tuple[str, bytes, str] | None = None
    if manifest_upload is not None and manifest_upload.filename:
        manifest = (
            manifest_upload.filename,
            manifest_upload.read(),
            manifest_upload.content_type or "text/csv",
        )
    try:
        results = api_client.bulk_create_jobs(files, manifest=manifest)
    except api_client.BadRequest as exc:
        return (
            render_template(
                "jobs_bulk.html", results=[], error=_format_error(exc.detail)
            ),
            200,
        )
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "jobs_bulk.html", results=results, summary=_summarise_bulk(results), error=None
    )


def _summarise_bulk(results: Any) -> dict[str, int]:
    """Created/duplicate/failed counts for the bulk-JD result summary — mirrors
    the résumé-upload ``_summarise_upload`` counting pattern."""
    rows = results if isinstance(results, list) else []
    return {
        "created": sum(1 for r in rows if r.get("outcome") == "created"),
        "duplicate": sum(1 for r in rows if r.get("outcome") == "duplicate"),
        "failed": sum(1 for r in rows if r.get("outcome") == "failed"),
    }


def _format_error(detail: Any) -> str:
    """Render a backend error body into a short human message.

    ``detail`` here is the WHOLE parsed JSON body (``api_client._raise_for_
    status`` passes ``response.json()`` through unmodified) — it arrives in
    two different shapes depending on which backend layer raised:

    * FastAPI/pydantic 422 validation bodies: ``{"detail": [{"type": ...,
      "loc": [...], "msg": ..., "input": ...}, ...]}`` — the pydantic error
      list is nested one level under ``"detail"``.
    * Our own ``AppError`` handler (``src/api/main.py``'s
      ``_app_error_handler``): ``{"code": ..., "message": ..., **context}`` —
      there is NO ``"detail"`` key at all here, so reading one would silently
      fall through to stringifying the whole envelope (a raw Python dict
      ``repr`` shown to a recruiter — the review finding this fixes).

    ``detail.get("detail") or detail.get("message")`` tries the FastAPI shape
    first, then ours, and recurses so a nested pydantic list still gets the
    ``msg``-joining treatment below rather than its own raw ``repr``.
    """
    if detail is None:
        return "Please correct the highlighted fields and try again."
    if isinstance(detail, list):
        messages = [
            str(item["msg"])
            for item in detail
            if isinstance(item, dict) and "msg" in item
        ]
        if messages:
            return "The upload was rejected: " + "; ".join(messages)
        return "Please correct the highlighted fields and try again."
    if isinstance(detail, dict):
        inner = detail.get("detail") or detail.get("message")
        if inner is not None:
            return _format_error(inner)
        return str(detail)
    return str(detail)


# Legal job-status edges (mirrors the backend's transition guard):
# draft→{open,archived}, open→{closed,archived}, closed→{archived}.
_LEGAL_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("open", "archived"),
    "open": ("closed", "archived"),
    "closed": ("archived",),
    "archived": (),
}
_TRANSITION_LABELS: dict[str, str] = {
    "open": "Open for applicants",
    "closed": "Close",
    "archived": "Archive",
}


# A résumé row is "terminal" once the backend has finished parsing it (or
# given up). While ANY row is still uploaded/parsing the résumés table keeps
# its HTMX poll trigger; once every row is terminal the trigger is dropped so
# the browser stops polling.
_TERMINAL_RESUME_STATUSES = ("parsed", "failed")
# Defensive cap on the free-text cover letter before it ever hits the network.
_MAX_COVER_LETTER_CHARS = 20000
# Bound the shortlist "Generating…" poll so a job that never yields ranked rows
# (e.g. Generate clicked before any résumé parsed) stops after ~20 min at 3s/poll
# with a give-up message, instead of polling forever. Matches hris's safety valve.
_MAX_SHORTLIST_POLL_ATTEMPTS = 400
# Bound the reverse-match "Finding matching jobs…" poll with the same safety
# valve/cap as the shortlist poll: reverse_match_job runs asynchronously, so a
# résumé whose run never lands (or a stack with no worker) stops after the cap
# with a give-up message instead of polling forever.
_MAX_MATCH_POLL_ATTEMPTS = 400


def _any_resume_pending(resumes: list[dict[str, Any]]) -> bool:
    return any(
        r.get("status") not in _TERMINAL_RESUME_STATUSES or r.get("reparse_queued")
        for r in resumes
    )


def _any_resume_parsed(resumes: list[dict[str, Any]]) -> bool:
    return any(r.get("status") == "parsed" for r in resumes)


def _jd_yielded_no_requirements(job: dict[str, Any]) -> bool:
    """Pilot defect 2026-09-10: a JD parse that yielded ZERO
    ``required_skills`` AND ZERO ``nice_to_have_skills`` gave the recruiter no
    signal at all. NIT (review): this does NOT mirror the backend's own
    all-zero refusal (``shortlist_service.assert_job_has_requirements``) —
    the API 409s a NEVER-parsed job too (``description_parsed`` NULL reads
    back as the same coalesced zero), whereas this UI check deliberately
    requires ``parsed_at`` to be set first, so a job that simply has not been
    parsed yet renders the ordinary "parsing…" state, not this disclosure.

    ``True`` only when the job HAS actually been parsed (``parsed_at``
    truthy) AND ``description_parsed`` is present with both skill lists
    empty. A never-parsed job (``parsed_at`` falsy, or ``description_parsed``
    still ``None`` despite a set ``parsed_at`` — a degenerate wire shape) is
    NOT this case; it has nothing to evaluate at all."""
    if not job.get("parsed_at"):
        return False
    parsed = job.get("description_parsed")
    if not isinstance(parsed, dict):
        return False
    return not parsed.get("required_skills") and not parsed.get("nice_to_have_skills")


def _fetch_jd_has_no_requirements(job_id: UUID) -> bool:
    """Shared by ``job_shortlist`` (full page load) and
    ``_render_shortlist_cards`` (the poll fragment + the POST Generate
    response) so the two routes cannot disagree about whether a job's JD
    carries no requirements — review MAJOR 2, the poll fragment used to have
    no way to know this at all and kept polling/promising "Generating…" for
    an already-refused job.

    Fetches ``get_job`` TOLERANTLY: a failure here just means the disclosure
    defaults to "nothing to disclose" (``False``) rather than taking the
    whole page/fragment down — this is a secondary, best-effort read
    alongside whichever primary read (``list_shortlist``/``list_resumes``)
    already owns the real 404/503 handling for its caller."""
    try:
        job = api_client.get_job(job_id)
    except (api_client.NotFound, api_client.BackendUnavailable):
        return False
    return _jd_yielded_no_requirements(job)


def _degraded_resume_count(resumes: list[dict[str, Any]]) -> int:
    """Live demo, 2026-09-09: a degraded parse (FU-7 §4 / ADR-030) is never
    projected and never ranked, but the shortlist page said nothing about it —
    every résumé showed ``parsed`` while one silently never joined the graph.
    Counts only résumés whose skills pass fell back to the keyword scan, not
    the whole pool and not the ranked remainder."""
    return sum(1 for r in resumes if r.get("degraded"))


def _fetch_job_assignees_and_hiring_managers(
    job_id: UUID,
) -> tuple[list[Any] | None, list[Any] | None]:
    """Item 2 — the assignment screen's two reads, fetched ONLY for a writer
    session (a non-writer's render would throw the data away, and the
    backend would 403 it anyway).

    TOLERANT of a backend failure on EITHER call: an assignment screen that
    cannot load is not worth failing the whole job-detail page over, so both
    default to a value the template can render without crashing (mirrors
    ``_fetch_jd_has_no_requirements``'s own tolerant-fetch discipline).

    **Review finding, 2026-09-17.** A failed ``assignees`` fetch used to
    default to ``[]`` — observationally IDENTICAL to a genuinely empty
    list — so the template rendered "No hiring manager is assigned... this
    requisition is invisible to hiring managers", a POSITIVE claim about the
    data that a failed read cannot support. Failure now defaults to
    ``None`` instead, which the template distinguishes from a real ``[]``
    and renders as "Assignments could not be loaded." — never a false claim
    about what the roster actually contains."""
    try:
        assignees: list[Any] | None = api_client.list_job_assignees(job_id)
    except (api_client.NotFound, api_client.BackendUnavailable, api_client.BadRequest):
        assignees = None
    try:
        hiring_managers: list[Any] | None = api_client.list_users(role="hiring_manager")
    except (api_client.NotFound, api_client.BackendUnavailable, api_client.BadRequest):
        hiring_managers = None
    return assignees, hiring_managers


#: Job page v2 tabs, in nav order. ``settings`` is a writer-only tab.
_JOB_TABS: tuple[str, ...] = (
    "overview",
    "candidates",
    "requirements",
    "shortlist",
    "settings",
)
_JOB_TABS_WRITER_ONLY: frozenset[str] = frozenset({"settings"})


def _use_job_page_v2() -> bool:
    """True when the v2 job page should render for this request.

    Sources, any one of which is enough: the global ``job_page_v2`` flag, or the
    signed-in CAS username being in ``job_page_v2_users``, or the user's own
    ``job_page_v2`` column (via ``g.cas_user``) being exactly True. A CAS-off
    session has no identity, so only the global flag counts there.
    """
    settings = get_settings()
    cas_user = getattr(g, "cas_user", None)
    username = cas_user.get("username") if cas_user else None
    column_on = (cas_user.get("job_page_v2") if cas_user else None) is True
    allowlist = {
        name.strip().lower()
        for name in settings.job_page_v2_users.split(",")
        if name.strip()
    }
    sources = (
        settings.job_page_v2,
        isinstance(username, str) and username.strip().lower() in allowlist,
        column_on,
    )
    return any(sources)


def _job_tabs_for_session() -> tuple[str, ...]:
    """The tabs this session is offered (HM and auditor get no Settings)."""
    if _is_writer_session():
        return _JOB_TABS
    return tuple(t for t in _JOB_TABS if t not in _JOB_TABS_WRITER_ONLY)


def _validated_job_tab(raw: str | None) -> str:
    """Map a raw ``tab`` value onto the enum. Anything else is Overview.

    The result is always one of this module's own constants, never ``raw``, so
    it is safe to reflect or put in a URL.
    """
    for tab in _job_tabs_for_session():
        if raw == tab:
            return tab
    return "overview"


def _list_pending_splits(job_id: UUID, job: dict[str, Any]) -> list[dict[str, Any]]:
    """Pending combined-export splits for the job page; never breaks the page."""
    try:
        listed = api_client.list_resume_splits(job_id)
    except (
        api_client.BackendUnavailable,
        api_client.BadRequest,
        api_client.NotFound,
    ):
        listed = []  # the listing is a convenience; never break the job page
    blind = bool(job.get("blind_review"))
    return [
        {**s, "source_filename": None if blind else s.get("source_filename")}
        for s in listed
    ]


def _latest_export_and_token(
    job_id: UUID,
) -> tuple[dict[str, Any] | None, str | None]:
    """The latest export and, only when it is ready, its one-shot download token."""
    try:
        export_latest = api_client.get_latest_resume_export(job_id)
    except (
        api_client.BackendUnavailable,
        api_client.BadRequest,
        api_client.NotFound,
    ):
        return None, None  # none yet, or a convenience that must not break
    if export_latest is not None and export_latest.get("status") == "ready":
        return export_latest, csrf.ensure_token(export_latest["id"], action="export")
    return export_latest, None


def _job_page_url(job_id: UUID, tab: str = "candidates") -> str:
    """The job page URL a candidate handler lands on.

    Bare ``/jobs/<id>`` when v2 is off (the v1 ``Location`` exactly); with v2 on
    it carries ``?tab=``. ``tab`` is a caller constant, never request input.
    """
    if _use_job_page_v2():
        return url_for("job_detail", job_id=job_id, tab=tab)
    return url_for("job_detail", job_id=job_id)


def _fetch_shortlist_teaser(job_id: UUID) -> list[dict[str, Any]] | None:
    """First five entries for the v2 Shortlist tab, in the backend's order (never
    re-sorted: the backend deliberately puts `not_eligible` last); `None` when the
    read failed (the template says so rather than claiming an empty shortlist).
    Reads `list_shortlist` only and mints no one-shot token (contract 2.4)."""
    try:
        entries = api_client.list_shortlist(job_id)
    except (
        api_client.BackendUnavailable,
        api_client.BadRequest,
        api_client.NotFound,
    ):
        return None
    ranked = [e for e in entries if isinstance(e, dict)]
    return ranked[:5]


def _render_job_detail(
    job_id: UUID,
    *,
    error: str | None = None,
    status_code: int = 200,
    tab: str = "overview",
) -> Any:
    v2_tab = _validated_job_tab(tab) if _use_job_page_v2() else None
    try:
        job = api_client.get_job(job_id)
        # Requirements and Settings show no résumé data (contract 2.4); v1 and
        # the other v2 tabs read the list exactly as before.
        resumes: list[Any] = (
            []
            if v2_tab in ("requirements", "settings", "shortlist")
            else api_client.list_resumes(job_id)
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    next_states = _LEGAL_TRANSITIONS.get(job.get("status", ""), ())
    assignees: list[Any] | None = []
    hiring_managers: list[Any] | None = []
    # v1 reads these on every render; v2 only on Settings. Writers only.
    if v2_tab in (None, "settings") and _is_writer_session():
        assignees, hiring_managers = _fetch_job_assignees_and_hiring_managers(job_id)
    pending_splits: list[dict[str, Any]] = []
    export_latest: dict[str, Any] | None = None
    export_csrf_token: str | None = None
    shortlist_entries: list[dict[str, Any]] | None = None
    shortlist_status: dict[str, Any] | None = None
    if v2_tab == "shortlist":
        shortlist_entries = _fetch_shortlist_teaser(job_id)
        # S2: tolerant, so an outage of just the status endpoint means no banner.
        shortlist_status = _fetch_shortlist_status(job_id)
    # v1 reads these on every render; v2 only on the tab that shows them.
    if _is_writer_session() and (v2_tab is None or v2_tab == "candidates"):
        pending_splits = _list_pending_splits(job_id, job)
        export_latest, export_csrf_token = _latest_export_and_token(job_id)
    if v2_tab is not None:
        return (
            render_template(
                "job_detail_v2.html",
                job=job,
                job_id=job_id,
                error=error,
                tab=v2_tab,
                tabs=_job_tabs_for_session(),
                resumes=resumes,
                resumes_pending=_any_resume_pending(resumes),
                resume_row_actions=_is_writer_session(),
                next_states=next_states,
                transition_labels=_TRANSITION_LABELS,
                job_assignees=assignees,
                hiring_managers=hiring_managers,
                pending_splits=pending_splits,
                export_latest=export_latest,
                export_csrf_token=export_csrf_token,
                shortlist_entries=shortlist_entries,
                shortlist_status=shortlist_status,
                jd_has_no_requirements=_jd_yielded_no_requirements(job),
                seniority_options=[(v, _readable(v)) for v in _SENIORITY_VALUES],
                employment_type_options=[
                    (v, _readable(v)) for v in _EMPLOYMENT_TYPE_VALUES
                ],
            ),
            status_code,
        )
    return (
        render_template(
            "job_detail.html",
            export_latest=export_latest,
            export_csrf_token=export_csrf_token,
            job=job,
            job_id=job_id,
            resumes=resumes,
            resumes_pending=_any_resume_pending(resumes),
            next_states=next_states,
            transition_labels=_TRANSITION_LABELS,
            error=error,
            job_assignees=assignees,
            hiring_managers=hiring_managers,
            pending_splits=pending_splits,
        ),
        status_code,
    )


@app.post("/jobs/<uuid:job_id>/resumes")
def upload_resumes(job_id: UUID) -> Any:
    """Multipart résumé upload. Consent is MANDATORY: if the recruiter did not
    tick the consent checkbox we do NOT call the backend at all — we re-render
    the job detail with an error, so no candidate bytes ever leave the browser
    without an explicit PIPEDA/FIPPA acknowledgement."""
    consent = (request.form.get("consent_acknowledged") or "").strip().lower() == "true"
    if not consent:
        return _render_job_detail(
            job_id,
            tab="candidates",
            error="You must confirm the candidate consented to this processing.",
            status_code=400,
        )
    uploads = request.files.getlist("files")
    files: list[tuple[str, bytes, str]] = [
        (
            upload.filename or "upload",
            upload.read(),
            upload.content_type or "application/octet-stream",
        )
        for upload in uploads
        if upload.filename
    ]
    if not files:
        return _render_job_detail(
            job_id,
            tab="candidates",
            error="Select at least one résumé file (PDF/DOCX, or a .zip of many).",
            status_code=400,
        )
    cover_letter_raw = request.form.get("cover_letter_text")
    cover_letter_text: str | None = None
    if cover_letter_raw:
        cover_letter_text = cover_letter_raw[:_MAX_COVER_LETTER_CHARS]

    cover_upload = request.files.get("cover_letter_file")
    cover_letter_file: tuple[str, bytes, str] | None = None
    if cover_upload is not None and cover_upload.filename:
        cover_letter_file = (
            cover_upload.filename,
            cover_upload.read(),
            cover_upload.content_type or "application/octet-stream",
        )

    manifest_upload = request.files.get("pairing_manifest")
    pairing_manifest: tuple[str, bytes, str] | None = None
    if manifest_upload is not None and manifest_upload.filename:
        pairing_manifest = (
            manifest_upload.filename,
            manifest_upload.read(),
            manifest_upload.content_type or "application/json",
        )
    try:
        results = api_client.upload_resumes(
            job_id,
            files,
            consent_acknowledged=True,
            cover_letter_text=cover_letter_text,
            cover_letter_file=cover_letter_file,
            pairing_manifest=pairing_manifest,
        )
    except api_client.BadRequest as exc:
        if exc.status_code == 403:
            abort(403)
        return _render_job_detail(
            job_id,
            error=_format_error(exc.detail),
            status_code=400,
            tab="candidates",
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    # Post-upload results summary (flash-style): the recruiter sees what
    # happened per-file — counts + any pairing warnings — on the job-detail
    # page they're redirected to. Warnings are the backend's STATIC English
    # strings, never filename-derived candidate PII.
    for message in _summarise_upload(results):
        flash(message)
    return redirect(_job_page_url(job_id))


def _summarise_upload(results: Any) -> list[str]:
    """Build a short human summary from the ``ResumeUploadResult[]`` the backend
    returns: an accepted/with-cover/duplicate/rejected count line, one line per
    rejection, and any per-file pairing warnings."""
    rows = results if isinstance(results, list) else []
    accepted = [r for r in rows if r.get("outcome") == "accepted"]
    with_cover = [r for r in accepted if r.get("cover_letter_filename")]
    duplicate = [r for r in rows if r.get("outcome") == "duplicate"]
    rejected = [r for r in rows if r.get("outcome") == "rejected"]

    summary = f"{len(accepted)} accepted"
    if with_cover:
        summary += f" ({len(with_cover)} with a cover letter)"
    if duplicate:
        summary += f", {len(duplicate)} duplicate"
    if rejected:
        summary += f", {len(rejected)} rejected"
    messages = [summary]
    for r in rejected:
        reason = r.get("reason") or "rejected"
        messages.append(f"Rejected {r.get('original_filename')}: {reason}")
    for r in rows:
        for warning in r.get("warnings") or []:
            messages.append(warning)
    return messages


def _summarise_roster_report(report: Any) -> list[str]:
    """Build the post-import flash summary for a Taleo candidate-roster
    upload (Sponsor requirements PR2 slice 3). The stale-shortlist sentence
    is UNCONDITIONAL — always present, never gated on whether anything
    actually changed — since the uplift is applied at RANK time and this
    reconciliation is not: an existing shortlist genuinely cannot reflect an
    import that happened after it was generated, and detecting whether it
    matters is out of scope (a plain, always-correct sentence is the
    requirement, not stale-shortlist detection)."""
    report = report if isinstance(report, dict) else {}
    matched = report.get("matched", 0)
    wa_changed = report.get("work_authorization_changed", 0)
    apsa_changed = report.get("internal_apsa_changed", 0)
    cupe_changed = report.get("internal_cupe_changed", 0)
    unmatched = len(report.get("unmatched_csv_rows") or [])
    messages = [
        f"{matched} matched ({wa_changed} work-authorization change(s), "
        f"{apsa_changed} APSA change(s), {cupe_changed} CUPE change(s))"
    ]
    if unmatched:
        messages.append(f"{unmatched} roster row(s) could not be matched to a résumé.")
    messages.append(
        "Any existing shortlist for this job does not reflect this import "
        "until it is regenerated."
    )
    return messages


@app.post("/jobs/<uuid:job_id>/candidate-roster")
def upload_candidate_roster(job_id: UUID) -> Any:
    """Sponsor requirements PR2 slice 3 — upload a Taleo "All Candidates"
    export to reconcile work-authorization + SFU-internal (APSA/CUPE) status
    onto this job's résumés. Guarded by the ORDINARY ``_csrf_gate`` page
    token (the opt-out hook), exactly like ``upload_resumes`` — no new
    one-shot slot."""
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _render_job_detail(
            job_id,
            tab="candidates",
            error="Select a candidate-roster CSV file to upload.",
            status_code=400,
        )
    content = upload.read()
    try:
        report = api_client.upload_candidate_roster(
            job_id,
            upload.filename,
            content,
            upload.content_type or "text/csv",
        )
    except api_client.BadRequest as exc:
        if exc.status_code == 403:
            abort(403)
        return _render_job_detail(
            job_id,
            error=_format_error(exc.detail),
            status_code=400,
            tab="candidates",
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    for message in _summarise_roster_report(report):
        flash(message)
    return redirect(_job_page_url(job_id))


_PAGE_ITEM = re.compile(r"(\d+)(?:\s*-\s*(\d+))?")


def _parse_page_list(raw: str) -> list[int]:
    """Parse ``"1-2, 5"`` into ``[1, 2, 5]`` (order kept, repeats kept so the
    API's duplicate finding still sees them). Empty text is an empty list;
    anything outside the grammar, a zero page or a backwards range raises
    ``ValueError``."""
    text = raw.strip()
    if not text:
        return []
    cap = get_settings().split_max_pages
    pages: list[int] = []
    for part in text.split(","):
        match = _PAGE_ITEM.fullmatch(part.strip())
        if match is None:
            raise ValueError(f"{part.strip()!r} is not a page or a page range")
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) is not None else first
        if first < 1 or last < first:
            raise ValueError(f"{part.strip()!r} is not a valid page range")
        if last - first + len(pages) >= cap:
            raise ValueError("the page list is too long")
        pages.extend(range(first, last + 1))
    return pages


def _format_page_list(pages: list[int]) -> str:
    """Inverse of :func:`_parse_page_list`: runs of consecutive ascending pages
    collapse to ``a-b``; everything else is kept in order."""
    out: list[str] = []
    i = 0
    while i < len(pages):
        j = i
        while j + 1 < len(pages) and pages[j + 1] == pages[j] + 1:
            j += 1
        out.append(str(pages[i]) if j == i else f"{pages[i]}-{pages[j]}")
        i = j + 1
    return ",".join(out)


def _join_numbers(values: list[int]) -> str:
    return ", ".join(str(v) for v in values)


_SPLIT_FAILURE_TEXT = {
    "unreadable_pdf": "the PDF could not be read",
}


def _split_findings(
    diagnostics: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Plain-words ``(informational, blocking)`` diagnostics. Applicant numbers
    are the same 1-based labels the review rows carry."""

    def nums(key: str) -> list[int]:
        raw = diagnostics.get(key) or []
        return [int(v) for v in raw if isinstance(v, int)]

    blocking: list[str] = []
    missing, duplicated = nums("missing"), nums("duplicated")
    if missing:
        blocking.append(
            f"Page(s) {_join_numbers(missing)} are missing: not assigned to "
            "any applicant or to the ignored pages."
        )
    if duplicated:
        blocking.append(f"Page(s) {_join_numbers(duplicated)} appear more than once.")
    for n in nums("merged"):
        blocking.append(
            f"Applicant {n} looks like it contains more than one person's pages."
        )
    for n in nums("misfiled_cover"):
        blocking.append(
            f"Applicant {n} has a cover letter filed as a résumé page, or a "
            "résumé page filed as a cover letter."
        )
    info: list[str] = []
    for n in nums("cover_only"):
        info.append(f"Applicant {n} will not be imported: only cover-letter pages.")
    for n in nums("low_text"):
        info.append(f"Applicant {n} will not be imported: too little readable text.")
    return info, blocking


def _submitted_row_numbers(form: Any) -> set[int]:
    return {
        int(m.group(1))
        for key in form
        if (m := re.fullmatch(r"(?:resume|cover)_pages_(\d+)", key))
    }


def _render_split_review(
    split_id: UUID,
    *,
    error: str | None = None,
    status_code: int = 200,
    submitted: Any = None,
) -> Any:
    """``submitted`` (a form mapping) re-renders the recruiter's own text after
    a rejected save instead of the stored version."""
    try:
        view = api_client.get_resume_split(split_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(403 if exc.status_code == 403 else 400)
    blind = bool(view.get("blind_review"))
    proposal = view.get("proposal") or {}
    rows: list[dict[str, Any]] = []
    for n, a in enumerate(proposal.get("applicants") or [], start=1):
        rows.append(
            {
                "n": n,
                "label": f"Applicant {n}",
                # Blind review: a name is never rendered, whatever the API sent.
                "name": "" if blind else (a.get("candidate_name") or ""),
                "resume": _format_page_list(list(a.get("resume_pages") or [])),
                "cover": _format_page_list(list(a.get("cover_letter_pages") or [])),
            }
        )
    for n in (len(rows) + 1, len(rows) + 2):
        rows.append(
            {
                "n": n,
                "label": f"Applicant {n} (new)",
                "name": "",
                "resume": "",
                "cover": "",
            }
        )
    ignored_text = _format_page_list(list(proposal.get("ignored_pages") or []))
    if submitted is not None:
        stored = len(proposal.get("applicants") or [])
        numbers = sorted(_submitted_row_numbers(submitted))
        rows = [
            {
                "n": n,
                "label": f"Applicant {n}" if n <= stored else f"Applicant {n} (new)",
                "name": (
                    "" if blind else str(submitted.get(f"candidate_name_{n}", ""))[:200]
                ),
                "resume": str(submitted.get(f"resume_pages_{n}", "")),
                "cover": str(submitted.get(f"cover_pages_{n}", "")),
            }
            for n in numbers
        ]
        ignored_text = str(submitted.get("ignored_pages", ""))
    info, blocking = _split_findings(view.get("diagnostics") or {})
    reason = str(view.get("failure_reason") or "")
    return (
        render_template(
            "split_review.html",
            back_tab="candidates" if _use_job_page_v2() else None,
            split=view,
            rows=rows,
            ignored=ignored_text,
            findings=info,
            blocking_findings=blocking,
            source_filename="" if blind else (view.get("source_filename") or ""),
            failure_text=_SPLIT_FAILURE_TEXT.get(
                reason, "the export could not be segmented"
            ),
            error=error,
        ),
        status_code,
    )


@app.post("/jobs/<uuid:job_id>/resumes/split-upload")
def split_upload(job_id: UUID) -> Any:
    """Queue the in-app split of combined Taleo export(s). Consent is checked
    here BEFORE any backend call, as ``upload_resumes`` does. Guarded by the
    ordinary ``_csrf_gate`` page token -- no exemption, no one-shot slot."""
    consent = (request.form.get("consent_acknowledged") or "").strip().lower() == "true"
    if not consent:
        return _render_job_detail(
            job_id,
            tab="candidates",
            error="You must confirm the candidates' consent to this processing.",
            status_code=400,
        )
    files: list[tuple[str, bytes, str]] = [
        (
            upload.filename or "export.pdf",
            upload.read(),
            upload.content_type or "application/pdf",
        )
        for upload in request.files.getlist("files")
        if upload.filename
    ]
    if not files:
        return _render_job_detail(
            job_id,
            tab="candidates",
            error="Select at least one combined Taleo export (PDF).",
            status_code=400,
        )
    try:
        result = api_client.split_upload(job_id, files, consent_acknowledged=True)
    except api_client.BadRequest as exc:
        if exc.status_code == 403:
            abort(403)
        flash(_format_error(exc.detail))
        return redirect(_job_page_url(job_id))
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    ids: list[UUID] = []
    raw_ids = result.get("split_ids") if isinstance(result, dict) else None
    for raw in raw_ids or []:
        try:
            ids.append(UUID(str(raw)))
        except ValueError:
            continue
    if not ids:
        flash("The export was not queued; please try again.")
        return redirect(_job_page_url(job_id))
    if len(ids) > 1:
        flash(
            f"{len(ids)} exports queued. Review this one first; the others are "
            "at: "
            + ", ".join(url_for("split_review", split_id=other) for other in ids[1:])
        )
    return redirect(url_for("split_review", split_id=ids[0]))


@app.post("/jobs/<uuid:job_id>/resumes/exports")
def export_start(job_id: UUID) -> Any:
    """Queue the background build of the job's résumé ZIP, then go back to the
    job page, which shows its status. Ordinary page-token CSRF: starting a build
    discloses nothing -- the file leaves only through :func:`export_download`."""
    try:
        api_client.start_resume_export(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        flash(_format_error(exc.detail))
    else:
        flash("Export started. It is built in the background; refresh to see it.")
    return redirect(_job_page_url(job_id))


@app.post("/resume-exports/<uuid:export_id>/download")
def export_download(export_id: UUID) -> Any:
    """AUDITED. Stream the built ZIP to the requester.

    Same guard shape as ``resume_document`` and for the same reason: the archive
    discloses every candidate at once, so it is a reveal by another route.
    Same-origin first, then a one-shot token in its own ``action="export"`` slot
    bound to the export id -- both before anything reaches the backend, so a
    forged submit can neither fetch the file nor write the audit row. POST, never
    a link: a link is prefetchable. ``no-store`` keeps it out of every cache.

    The hidden ``job_id`` is attacker-controllable form input: it is parsed as a
    UUID and the redirect is built with ``url_for``, never echoed.
    """
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(
        export_id, request.form.get(csrf.FORM_FIELD), action="export"
    ):
        abort(403)
    try:
        body, disposition = api_client.download_resume_export(export_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.Conflict:
        flash("This export is not ready, has expired, or its file is missing.")
        try:
            job_id = UUID((request.form.get("job_id") or "").strip())
        except ValueError:
            return redirect(url_for("index"))
        return redirect(_job_page_url(job_id))
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return Response(
        body,
        mimetype="application/zip",
        headers={
            "Content-Disposition": disposition
            or f'attachment; filename="resumes-{export_id}.zip"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/resume-splits/<uuid:split_id>")
def split_review(split_id: UUID) -> Any:
    return _render_split_review(split_id)


def _split_posted_version() -> int | None:
    try:
        return int(request.form.get("proposal_version", ""))
    except ValueError:
        return None


@app.post("/resume-splits/<uuid:split_id>/correct")
def split_correct(split_id: UUID) -> Any:
    version = _split_posted_version()
    if version is None:
        return _render_split_review(
            split_id,
            error="The proposal version is missing or not a number; reload the page.",
            status_code=400,
        )
    numbers = sorted(_submitted_row_numbers(request.form))
    if len(numbers) > get_settings().split_max_pages:
        return _render_split_review(
            split_id,
            error="Too many applicant rows were submitted.",
            status_code=400,
        )
    applicants: list[dict[str, Any]] = []
    try:
        for n in numbers:
            resume = _parse_page_list(request.form.get(f"resume_pages_{n}", ""))
            cover = _parse_page_list(request.form.get(f"cover_pages_{n}", ""))
            if resume or cover:
                applicants.append(
                    {
                        # The API blanks it on a blind job; it only echoes
                        # the name the page showed (hidden field per row).
                        "candidate_name": request.form.get(f"candidate_name_{n}", "")[
                            :200
                        ],
                        "resume_pages": resume,
                        "cover_letter_pages": cover,
                    }
                )
        ignored = _parse_page_list(request.form.get("ignored_pages", ""))
    except ValueError as exc:
        return _render_split_review(
            split_id,
            error=f"Check the page lists: {exc}. Use pages like 1-2,5.",
            status_code=400,
            submitted=request.form,
        )
    try:
        api_client.correct_resume_split(
            split_id,
            proposal_version=version,
            applicants=applicants,
            ignored_pages=ignored,
        )
    except api_client.Conflict as exc:
        return _render_split_review(
            split_id,
            error=(
                "Someone else changed this split (or it can no longer be "
                f"edited): {_format_error(exc.detail)}. The page below shows "
                "the current version; re-apply your edits if needed."
            ),
            status_code=409,
        )
    except api_client.BadRequest as exc:
        return _render_split_review(
            split_id,
            error=_format_error(exc.detail),
            status_code=400,
            submitted=request.form,
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("split_review", split_id=split_id))


def _summarise_split_accept(results: Any) -> str:
    """Counts only -- never a filename or name, so a blind-review job cannot
    leak one through the flash."""
    rows = results if isinstance(results, list) else []
    counts = {"accepted": 0, "duplicate": 0, "rejected": 0}
    for r in rows:
        if isinstance(r, dict) and r.get("outcome") in counts:
            counts[str(r["outcome"])] += 1
    message = f"{counts['accepted']} accepted"
    if counts["duplicate"]:
        message += f", {counts['duplicate']} duplicate"
    message += f", {counts['rejected']} rejected"
    return message + " from the split export."


def _redirect_to_split_job(split_id: UUID) -> Any:
    try:
        job_id = UUID(str(api_client.get_resume_split(split_id).get("job_id")))
    except (api_client.BackendError, ValueError):
        return redirect(url_for("index"))
    return redirect(_job_page_url(job_id))


@app.post("/resume-splits/<uuid:split_id>/accept")
def split_accept(split_id: UUID) -> Any:
    version = _split_posted_version()
    if version is None:
        return _render_split_review(
            split_id,
            error="The proposal version is missing or not a number; reload the page.",
            status_code=400,
        )
    try:
        results = api_client.accept_resume_split(split_id, proposal_version=version)
    except api_client.Conflict as exc:
        return _render_split_review(
            split_id, error=_format_error(exc.detail), status_code=409
        )
    except api_client.BadRequest as exc:
        return _render_split_review(
            split_id, error=_format_error(exc.detail), status_code=400
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    flash(_summarise_split_accept(results))
    return _redirect_to_split_job(split_id)


@app.post("/resume-splits/<uuid:split_id>/discard")
def split_discard(split_id: UUID) -> Any:
    try:
        api_client.discard_resume_split(split_id)
    except api_client.Conflict as exc:
        return _render_split_review(
            split_id, error=_format_error(exc.detail), status_code=409
        )
    except api_client.BadRequest as exc:
        return _render_split_review(
            split_id, error=_format_error(exc.detail), status_code=400
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return _redirect_to_split_job(split_id)


@app.get("/jobs/<uuid:job_id>/resumes-table")
def resumes_table(job_id: UUID) -> Any:
    """HTMX poll fragment. While any résumé row is still uploaded/parsing it
    keeps its ``hx-trigger`` so the browser re-polls every 3s; once every row
    is terminal (parsed/failed) it renders without the trigger, so polling
    stops."""
    try:
        resumes = api_client.list_resumes(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "resumes_table.html",
        job_id=job_id,
        resumes=resumes,
        resumes_pending=_any_resume_pending(resumes),
        resume_row_actions=_use_job_page_v2() and _is_writer_session(),
    )


@app.post("/jobs/<uuid:job_id>/resumes/reparse-all")
def resumes_reparse_all(job_id: UUID) -> Any:
    """Queue a re-parse of every eligible résumé in the job (S3/S4). Guarded by
    the ordinary page-token CSRF hook; error mapping mirrors ``reparse_job``."""
    try:
        counts = api_client.reparse_all(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    flash(
        f"Queued {counts['queued']} for re-parse. "
        f"Skipped: {counts['skipped_in_flight']} in progress, "
        f"{counts['skipped_withdrawn']} withdrawn, "
        f"{counts['skipped_already_queued']} already queued."
    )
    return redirect(_job_page_url(job_id))


@app.get("/jobs/<uuid:job_id>")
def job_detail(job_id: UUID) -> Any:
    return _render_job_detail(job_id, tab=request.args.get("tab", ""))


@app.get("/jobs/<uuid:job_id>/parse-status")
def parse_status(job_id: UUID) -> Any:
    """HTMX poll fragment. While ``parsed_at`` is null it renders a
    ``parsing…`` badge AND keeps its ``hx-trigger`` so the browser polls again;
    once the LLM sets ``parsed_at`` it renders the required-skill pills WITHOUT
    the trigger, so polling stops."""
    try:
        job = api_client.get_job(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template("parse_status.html", job=job)


@app.post("/jobs/<uuid:job_id>/status")
def transition_status(job_id: UUID) -> Any:
    to = (request.form.get("to") or "").strip()
    # v2 only: a hidden ``tab`` says where the click came from. It is mapped
    # onto the tab enum and never used raw; v1 ignores it entirely.
    tab = _validated_job_tab(request.form.get("tab")) if _use_job_page_v2() else ""
    try:
        api_client.transition_status(job_id, to)
    except api_client.Conflict as exc:
        return _render_job_detail(
            job_id, error=_format_error(exc.detail), status_code=409, tab=tab
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # Security finding fix/auth-boundary-fails-open (F4): ADR-033 made
        # every write route 403 a non-writer CAS session (`require_session_role`),
        # which this view's caller never used to see. Left uncaught, this
        # propagated as an unhandled 500 for a hiring_manager/auditor clicking
        # the control. Render the actual backend status (usually 403) instead.
        abort(exc.status_code)
    if tab and tab != "overview":
        return redirect(url_for("job_detail", job_id=job_id, tab=tab))
    return redirect(url_for("job_detail", job_id=job_id))


#: The columns ``POST /jobs/<id>/details`` is allowed to touch. Not a general
#: passthrough of ``request.form`` into ``JobUpdate``: that would let a crafted
#: post reach ``blind_review`` (the widest-blast-radius write in the product —
#: it permanently un-blinds every résumé under the job) or ``description_raw``
#: through a form that renders neither. ``update_job`` has its own
#: ``_UPDATABLE_JOB_COLUMNS`` allowlist; this is the same discipline one hop out.
_EDITABLE_DETAIL_FIELDS = (
    "title",
    "min_years",
    "seniority",
    "employment_type",
    "department",
    "location",
)

_SENIORITY_VALUES: tuple[str, ...] = get_args(Seniority)
_EMPLOYMENT_TYPE_VALUES: tuple[str, ...] = get_args(EmploymentType)


def _readable(code: str) -> str:
    return code.replace("_", " ").capitalize()


def _validate_detail_payload(payload: dict[str, Any]) -> str | None:
    """Validate (and normalise in place) the Job details fields before any PATCH.

    Returns a message for the first problem, else ``None``. ``min_years`` is
    converted to ``int`` in ``payload``; blank optionals stay ``None`` (unset).
    """
    if "title" in payload:
        title = payload["title"]
        if title is None or len(title) < 2:
            return "The title must be at least 2 characters."
    if "min_years" in payload and payload["min_years"] is not None:
        raw = payload["min_years"]
        if not re.fullmatch(r"[0-9]+", raw):
            return "Minimum years must be a whole number from 0 to 50."
        years = int(raw)
        if not 0 <= years <= 50:
            return "Minimum years must be a whole number from 0 to 50."
        payload["min_years"] = years
    for field, allowed in (
        ("seniority", _SENIORITY_VALUES),
        ("employment_type", _EMPLOYMENT_TYPE_VALUES),
    ):
        value = payload.get(field)
        if value is not None and value not in allowed:
            return f"{_readable(field)} must be one of the listed options."
    return None


@app.post("/jobs/<uuid:job_id>/details")
def edit_job_details(job_id: UUID) -> Any:
    """SPONSOR 2026-09-03 — fill or override Department and Campus by hand.

    The backend has accepted both columns on ``PATCH /jobs/{id}`` since Phase 6
    and no screen ever called it, so the 23 requisitions bulk-uploaded as files
    had no way to acquire either. The JD parse now fills them too, but it can
    only report what a posting states, and these JDs mostly do not state a
    campus — one of 26 mentions one, and it mentions two. **Typing it is the
    primary path, not the fallback.**

    Deliberately thin. The value goes to the backend as typed (trimmed only):
    ``JobUpdate`` canonicalises "bby" to "Burnaby" in ONE place shared with the
    bulk manifest and any raw API caller, and a second copy of that rule here
    is precisely how the two drift. An emptied box sends ``None`` — "unset" —
    rather than an empty string, which would sit in the column as a value.

    A field the form did not submit is not sent at all, honouring
    ``JobUpdate``'s omit-means-unchanged convention: this route must not be able
    to blank a column it was never asked about. If nothing was submitted it
    redirects without calling the backend — a no-op PATCH would still bump
    ``updated_at``, which the jobs list now renders as "Updated".

    Anti-forgery is the ``_csrf_gate`` hook's job (opt-OUT, so this route was
    protected the moment it was added). The ``BadRequest`` branch is the same
    ADR-033 lesson as ``transition_status``: a non-writer session gets a 403
    from the backend, and leaving it uncaught turns that into a 500.
    """
    payload: dict[str, Any] = {}
    for field in _EDITABLE_DETAIL_FIELDS:
        if field not in request.form:
            continue
        payload[field] = (request.form.get(field) or "").strip() or None
    problem = _validate_detail_payload(payload)
    if problem is not None:
        return _render_job_detail(
            job_id, error=problem, status_code=400, tab="settings"
        )
    if not payload:
        return redirect(_job_page_url(job_id, "settings"))
    try:
        api_client.patch_job(job_id, payload)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "settings"))


@app.post("/jobs/<uuid:job_id>/requirements")
def edit_job_requirements(job_id: UUID) -> Any:
    """SPONSOR §I4 — enter or change the manager's additional requirements on a
    job that already exists.

    Reported from the pilot box as *"i see no manager skills preference
    input"*, and the gap was total: the only input was on the CREATE form, and
    all 23 pilot requisitions arrived through the BULK uploader, which has no
    such field. Not one of them could ever have had a note.

    **Its own route rather than sharing ``edit_job_details``**, even though
    both are one-field PATCHes to the same resource. The consequences differ:
    this one costs an LLM call (the backend enqueues ``extract_manager_prompt``
    whenever the field is present) and invalidates the shortlist. Folding it
    into the department/campus form would resend the note on every campus fix
    and burn an extraction each time.

    An emptied box sends ``None``, not ``''`` — the ranking combine reads null
    as *nobody asked* and marks that sub-score unmeasured, where an empty
    string would assert the manager listed nothing. Nothing else in the form is
    forwarded, so a crafted extra field cannot ride along.
    """
    if "additional_requirements" not in request.form:
        return redirect(_job_page_url(job_id, "requirements"))
    note = (request.form.get("additional_requirements") or "").strip() or None
    try:
        api_client.patch_job(job_id, {"additional_requirements": note})
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # Same ADR-033 lesson as ``transition_status``: a non-writer session
        # gets a 403 from the backend, and leaving it uncaught is a 500.
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "requirements"))


@app.post("/jobs/<uuid:job_id>/reparse")
def reparse_job(job_id: UUID) -> Any:
    """Re-queue a JD parse that failed or was stranded.

    Mirrors ``transition_status``'s error handling exactly, including the
    ``BadRequest``/403 branch: ADR-033 made every write route 403 a non-writer
    CAS session, and a view that leaves that uncaught turns a hiring manager's
    click into an unhandled 500.
    """
    try:
        api_client.reparse_job(job_id)
    except api_client.Conflict as exc:
        return _render_job_detail(
            job_id,
            error=_format_error(exc.detail),
            status_code=409,
            tab="requirements",
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "requirements"))


@app.post("/jobs/<uuid:job_id>/assignees")
def add_job_assignee_route(job_id: UUID) -> Any:
    """Item 2 (ADR-020 §2) — assign a hiring manager to ``job_id``.

    Mirrors ``blind_review``'s error handling exactly: the ``BadRequest``
    branch is load-bearing — a non-admin/recruiter session (or the
    CAS-disabled dev-admin sentinel, which the backend also 403s here) must
    surface as a plain 403, never an unhandled 500."""
    user_id_raw = (request.form.get("user_id") or "").strip()
    try:
        user_id = UUID(user_id_raw)
    except ValueError:
        abort(400)
    try:
        api_client.add_job_assignee(job_id, user_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "settings"))


@app.post("/jobs/<uuid:job_id>/assignees/<uuid:user_id>/remove")
def remove_job_assignee_route(job_id: UUID, user_id: UUID) -> Any:
    """Item 2 (ADR-020 §2) — remove a hiring-manager assignment. Same error
    handling as ``add_job_assignee_route`` above."""
    try:
        api_client.remove_job_assignee(job_id, user_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "settings"))


@app.post("/jobs/<uuid:job_id>/description")
def edit_job_description(job_id: UUID) -> Any:
    """Item 5 (zero-requirements JD recovery) — a draft-only editor for
    ``description_raw``. Its OWN route, like ``edit_job_requirements``,
    forwarding ONLY ``description_raw`` — never the whole form — to
    ``api_client.patch_job``. A backend 409 (``api_client.Conflict`` — the
    job has left 'draft', mirrored by ``job_service.update_job``'s route-
    level gate) re-renders the job-detail page with the reason, exactly like
    ``reparse_job``'s own ``Conflict`` handling, rather than aborting."""
    if "description_raw" not in request.form:
        return redirect(_job_page_url(job_id, "requirements"))
    description_raw = request.form.get("description_raw") or ""
    try:
        api_client.patch_job(job_id, {"description_raw": description_raw})
    except api_client.Conflict as exc:
        # Review finding, 2026-09-17: a bare 409 body used to be returned
        # here, contradicting this docstring's own claim and leaving the
        # user on a blank error page rather than the job they were editing.
        # Mirrors `reparse_job`'s own Conflict handling exactly: re-render
        # the whole job-detail page with the reason.
        return _render_job_detail(
            job_id,
            error=_format_error(exc.detail),
            status_code=409,
            tab="requirements",
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "requirements"))


@app.post("/jobs/<uuid:job_id>/blind-review")
def blind_review(job_id: UUID) -> Any:
    desired = (request.form.get("blind_review") or "").strip().lower() in (
        "true",
        "1",
        "on",
        "yes",
    )
    try:
        api_client.patch_job(job_id, {"blind_review": desired})
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the identical F4 comment on transition_status above.
        abort(exc.status_code)
    return redirect(_job_page_url(job_id, "settings"))


def _mint_card_tokens(
    entries: list[dict[str, Any]] | None, *, action: str = "reveal"
) -> dict[str, str]:
    """Ensure one per-résumé CSRF token per shortlist card is live (FU-4/D4).

    Returns a ``str(resume_id) -> token`` mapping the card template indexes by
    its own entry's résumé id, so every card on one render carries an
    independently valid, independently one-shot token. Entries without a usable
    ``resume_id`` are skipped rather than minting an unusable slot.

    FU-8/ADR-026: ``action`` defaults to ``"reveal"`` (unchanged pre-existing
    behaviour); each card's withdraw control mints a SEPARATE set of tokens by
    calling this again with ``action="withdraw"``, so the two audited actions
    on one card never share a slot.

    Security finding S2: uses :func:`csrf.ensure_token`, not
    :func:`csrf.issue_token` — a shortlist render used to unconditionally
    re-mint every card's slot, so simply VISITING the shortlist after opening
    a résumé's own detail page silently invalidated that résumé's still-live
    reveal/withdraw token, 403ing the résumé page's own form. Reusing a
    still-live token when one already exists (minting only when the slot is
    genuinely empty) fixes that while keeping every poll's cards in sync,
    same as before.
    """
    tokens: dict[str, str] = {}
    for entry in entries or []:
        resume_id = entry.get("resume_id") if isinstance(entry, dict) else None
        if resume_id is None:
            continue
        tokens[str(resume_id)] = csrf.ensure_token(resume_id, action=action)
    return tokens


@app.get("/jobs/<uuid:job_id>/shortlist")
def job_shortlist(job_id: UUID) -> Any:
    # Blind by design: no `reveal` kwarg is ever passed here — the shortlist
    # list read is unconditionally redacted, matching
    # `shortlist_service.list_for_job` accepting no such parameter either.
    try:
        entries = api_client.list_shortlist(job_id)
        # Gate "Generate": ranking a job with no parsed résumé yields an empty
        # shortlist and an endless "Generating…" poll — so disable the button
        # until at least one résumé has finished parsing.
        resumes = api_client.list_resumes(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    # Pilot defect 2026-09-10: fetched SEPARATELY from the pair above, and
    # tolerantly (`_fetch_jd_has_no_requirements`) — every pre-existing caller
    # of this route only ever stubbed `list_shortlist`/`list_resumes`, so a
    # job-detail fetch entangled with their own NotFound/BackendUnavailable
    # handling would 404/503 every one of them. A failure here just means the
    # disclosure defaults to "nothing to disclose" rather than taking the
    # whole page down.
    jd_has_no_requirements = _fetch_jd_has_no_requirements(job_id)
    # F1 (review findings, 2026-08-18): a full page load must fetch and honor
    # the ranking status EXACTLY like `_render_shortlist_cards` already does —
    # otherwise a reload during an in-flight Regenerate (`shortlist_state =
    # 'ranking'`) renders `shortlist_cards.html` with no status at all, so it
    # has no `hx-trigger` and no banner: the original no-feedback defect,
    # reproduced via a page reload instead of the poll fragment. Shared helper
    # so the two call sites' NotFound/BackendUnavailable handling cannot drift
    # apart.
    shortlist_status = _fetch_shortlist_status(job_id)
    return render_template(
        "shortlist_list.html",
        job_id=job_id,
        latest_decisions=_fetch_latest_decisions(job_id),
        entries=entries,
        shortlist_status=shortlist_status,
        any_resume_parsed=_any_resume_parsed(resumes),
        jd_has_no_requirements=jd_has_no_requirements,
        degraded_count=_degraded_resume_count(resumes),
        attempt=0,
        max_attempts=_MAX_SHORTLIST_POLL_ATTEMPTS,
        # The included `shortlist_cards.html` carries one reveal form per card,
        # all posting to the SAME guarded route, so each card needs its OWN
        # token keyed by its own résumé id (FU-4/D4).
        csrf_tokens=_mint_card_tokens(entries),
        # FU-8/ADR-026: each card's withdraw control needs its OWN token,
        # independent of the reveal token above (same résumé id, different
        # action).
        withdraw_csrf_tokens=_mint_card_tokens(entries, action="withdraw"),
        # SPONSOR 2026-09-02 §O2 follow-on: the per-card declaration control
        # posts to `shortlist_work_authorization`, which is guarded by the
        # ORDINARY `_csrf_gate` hook (the session-wide, reusable page token
        # every other shortlist-page control already uses) — NOT a third
        # one-shot slot here. Security + review measured a third per-card
        # slot against MAX_TOKENS_PER_SESSION=64: at 22 cards the earliest
        # reveal tokens are already evicted, at 32 every reveal token is
        # dead. `csrf_page_token` is already in every template's context
        # (see the `_render_...` context processor), so nothing extra is
        # minted here.
    )


def _fetch_latest_decisions(job_id: UUID) -> dict[str, dict[str, Any]]:
    """Latest human decision per résumé id (string key), for the read-only
    card badges. Tolerant: any failure means no badges, never a broken page."""
    try:
        raw = api_client.get_job_latest_decisions(job_id)
    except api_client.BackendError:
        return {}
    if not isinstance(raw, list):
        return {}
    return {
        str(b["resume_id"]): b for b in raw if isinstance(b, dict) and "resume_id" in b
    }


@app.post("/jobs/<uuid:job_id>/shortlist")
def generate_shortlist(job_id: UUID) -> Any:
    """Enqueue the ranking job, then return the pollable ``shortlist-cards``
    fragment. Ranking runs asynchronously on the backend, so the fragment comes
    back empty → it shows "Generating…" and keeps its ``hx-trigger`` until the
    ranked entries appear."""
    try:
        api_client.generate_shortlist(job_id)
    except api_client.Conflict as exc:
        # Pilot defect 2026-09-10: the zero-requirements refusal
        # (`shortlist_service.assert_job_has_requirements`) is a well-formed,
        # expected 409 -- NOT an error state to abort out to. `Conflict`
        # subclasses `BadRequest`, so this must be caught FIRST or the
        # generic handler below would abort(409) instead of disclosing why.
        return _render_shortlist_cards(
            job_id, conflict_reason=_format_error(exc.detail)
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the F4 comment on transition_status above.
        abort(exc.status_code)
    return _render_shortlist_cards(job_id)


@app.get("/jobs/<uuid:job_id>/shortlist-cards")
def shortlist_cards(job_id: UUID) -> Any:
    """HTMX poll fragment. While the (blind) shortlist read is still empty it
    renders "Generating…" AND keeps its ``hx-trigger`` so the browser re-polls
    every 3s; once ranked entries exist it renders the cards WITHOUT the
    trigger, so polling stops. A bounded ``attempt`` counter (clamped
    server-side) stops the poll after ``_MAX_SHORTLIST_POLL_ATTEMPTS`` with a
    give-up message, so a job that never produces entries doesn't poll forever."""
    attempt = request.args.get("attempt", default=0, type=int) or 0
    attempt = max(0, min(attempt, _MAX_SHORTLIST_POLL_ATTEMPTS))
    return _render_shortlist_cards(job_id, attempt=attempt)


def _fetch_shortlist_status(job_id: UUID) -> dict[str, Any] | None:
    """Shared by both the full-page route and the poll-fragment route (F1,
    review findings 2026-08-18) so their NotFound/BackendUnavailable handling
    cannot drift apart.

    fix/regenerate-shortlist-no-feedback: fetch the status UNCONDITIONALLY,
    even when `entries` is non-empty. It used to be gated on `not entries`
    (correct back when the only server-side state was FU-7's fail-closed
    `awaiting_llm`, which only ever coexists with an empty shortlist) — but
    Regenerate has entries already on screen AND a new run in flight at the
    same time (`jobs.shortlist_state = 'ranking'`), so the template needs
    this fetched every time to tell "stale but a new run is coming" apart
    from "these are current". A NotFound here still 404s (the job is
    genuinely gone); a transient backend outage on JUST the status endpoint
    degrades gracefully to the ordinary path (`None`), never a 500.
    """
    try:
        status: dict[str, Any] = api_client.get_shortlist_status(job_id)
        return status
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable:
        return None


def _render_shortlist_cards(
    job_id: UUID, *, attempt: int = 0, conflict_reason: str | None = None
) -> Any:
    # Blind by design: no `reveal` kwarg is ever passed here — the card-render
    # read is unconditionally redacted, exactly like the list read above.
    try:
        entries = api_client.list_shortlist(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    shortlist_status = _fetch_shortlist_status(job_id)
    # Review MAJOR 2: the standalone poll route (GET /shortlist-cards) has no
    # other path to this fact, so it must fetch it the SAME tolerant way
    # `job_shortlist` does — otherwise a poll against an already-refused job
    # keeps rendering "Generating…" with a live `hx-trigger` for up to
    # ~20 minutes.
    jd_has_no_requirements = _fetch_jd_has_no_requirements(job_id)
    return render_template(
        "shortlist_cards.html",
        job_id=job_id,
        entries=entries,
        shortlist_status=shortlist_status,
        latest_decisions=_fetch_latest_decisions(job_id),
        conflict_reason=conflict_reason,
        jd_has_no_requirements=jd_has_no_requirements,
        attempt=attempt,
        max_attempts=_MAX_SHORTLIST_POLL_ATTEMPTS,
        # Each poll re-renders the cards; `_mint_card_tokens` (S2:
        # `csrf.ensure_token`) reuses whatever is already live for a résumé
        # already present rather than re-minting, so repeated polls neither
        # grow the mapping nor evict unrelated tokens NOR invalidate a token
        # the browser already has on screen from a previous poll.
        csrf_tokens=_mint_card_tokens(entries),
        withdraw_csrf_tokens=_mint_card_tokens(entries, action="withdraw"),
    )


@app.get("/shortlist/<uuid:entry_id>")
def shortlist_entry_detail(entry_id: UUID) -> Any:
    try:
        raw = api_client.get_shortlist_entry(entry_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    # THE HONESTY GUARD (weight * score = contribution, "no generation-time
    # weights -> no contribution shown") lives in EXACTLY ONE place:
    # ``src.services.explanation.shortlist_entry_explanation``. This route
    # never re-derives that arithmetic itself, and the template renders only
    # what the explanation object already computed.
    #
    # A raw payload that fails validation (a legacy/malformed row missing a
    # field ``ShortlistEntry`` requires) degrades to ``explanation=None``
    # rather than a 500 -- the template still shows the bare rank/label/score
    # (identical to the pre-slice stub), it just omits the score-composition
    # and evidence panels, which cannot be shown honestly without a
    # well-formed DTO.
    #
    # ``api_client.get_shortlist_entry`` is typed ``-> Any`` (whatever JSON the
    # backend sent), so a non-object payload must degrade here too rather than
    # raise ``AttributeError`` on ``.items()`` -- a 500 defeats the whole point
    # of the fallback.
    payload: dict[str, Any] = raw if isinstance(raw, dict) else {}
    explanation: ShortlistExplanation | None
    entry: ShortlistEntry | _EntryHeader
    known = {k: v for k, v in payload.items() if k in _SHORTLIST_ENTRY_FIELDS}
    try:
        entry = ShortlistEntry.model_validate(known)
        explanation = shortlist_entry_explanation(entry)
    except ValidationError as exc:
        # NOT silent: this page is a compliance artifact, and a silent swallow
        # makes genuine corruption indistinguishable from an ordinary legacy
        # row. Logs the entry id ONLY -- never a candidate field, and never the
        # payload, which would defeat the redaction boundary in the log file.
        logger.warning(
            "shortlist entry %s: detail payload failed ShortlistEntry "
            "validation (%d error(s)); rendering without the explanation panel",
            entry_id,
            exc.error_count(),
        )
        entry = _entry_header(known)
        explanation = None
    # The template is handed the VALIDATED DTO (or the coerced header), never
    # the raw payload -- so a field the backend should not have sent has no
    # route to the page at all.
    return render_template(
        "shortlist_entry.html",
        entry=entry,
        explanation=explanation,
        iq=_fetch_interview_questions(entry_id),
        decisions=_fetch_decisions(entry_id),
        entry_id=entry_id,
    )


def _fetch_decisions(entry_id: UUID) -> dict[str, Any]:
    """The decision panel's state, tolerant: any failure (or a payload that is
    not an object) degrades to ``unavailable``, which the template renders
    WITHOUT the form -- never an empty history that would invite a decision
    recorded blind to what is already there."""
    try:
        raw = api_client.get_human_decisions(entry_id)
    except api_client.BackendError:
        return {"unavailable": True}
    if not isinstance(raw, dict):
        return {"unavailable": True}
    return raw


@app.post("/shortlist/<uuid:entry_id>/decision-record")
def record_human_decision(entry_id: UUID) -> Any:
    """Record a human decision, then PRG back to the entry page. Ordinary
    page-token CSRF (shared budget; no per-card one-shot token). Who decided
    comes from the session on the backend, never from this form."""
    decision = request.form.get("decision", "")
    rationale = request.form.get("rationale", "")
    try:
        api_client.record_human_decision(entry_id, decision, rationale)
    except api_client.NotFound:
        abort(404)
    except api_client.BadRequest as exc:
        flash(_format_error(exc.detail))
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("shortlist_entry_detail", entry_id=entry_id))


def _fetch_interview_questions(entry_id: UUID) -> dict[str, Any]:
    """The panel's state, tolerant: any failure degrades to ``unavailable``
    (never ``none``, which would offer a Generate form) so the
    entry page itself never breaks on the questions fetch."""
    try:
        raw = api_client.get_interview_questions(entry_id)
    except api_client.BackendError:
        return {"status": "unavailable"}
    return raw if isinstance(raw, dict) else {"status": "none"}


@app.get("/shortlist/<uuid:entry_id>/interview-questions-panel")
def interview_questions_panel(entry_id: UUID) -> Any:
    try:
        raw = api_client.get_interview_questions(entry_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendError:
        return render_template(
            "_interview_questions_panel.html",
            iq={"status": "unavailable"},
            entry_id=entry_id,
        )
    iq = raw if isinstance(raw, dict) else {"status": "none"}
    return render_template("_interview_questions_panel.html", iq=iq, entry_id=entry_id)


@app.post("/shortlist/<uuid:entry_id>/interview-questions")
def request_interview_questions(entry_id: UUID) -> Any:
    """Enqueue question generation, then PRG back to the entry page. Ordinary
    page-token CSRF (shared budget; no per-card one-shot token)."""
    try:
        api_client.request_interview_questions(entry_id)
    except api_client.NotFound:
        abort(404)
    except api_client.Conflict:
        flash("Interview questions are already being generated for this entry.")
    except api_client.BadRequest as exc:
        flash(_format_error(exc.detail))
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("shortlist_entry_detail", entry_id=entry_id))


def _render_resume_detail(
    resume_id: UUID,
    resume: dict[str, Any],
    *,
    revealed: bool,
    error: str | None = None,
    status_code: int = 200,
) -> Any:
    """Shared by BOTH ``resume_detail`` (GET) and ``resume_reveal`` (POST).

    2026-09-09, reached a user: ``resume_reveal`` used to re-render
    ``resume_detail.html`` by hand with only ``resume``/``current_year``/
    ``revealed`` — none of the four one-shot CSRF tokens the template's forms
    need. Jinja renders an undefined variable as ``""``, not an error, so
    every audited form on the just-revealed page (withdraw/reinstate,
    document, work-authorization) silently carried an empty token and was
    403'd on the very next click. One helper that ensures all four are live
    and is the ONLY thing either route calls means the two renders cannot
    drift apart again.

    Uses :func:`csrf.ensure_token`, not :func:`csrf.issue_token` — see that
    function's docstring for why unconditional re-minting is wrong here. The
    token is no longer rotated on every render of this page, only ever
    minted once and then consumed one-shot, same as before this fix.

    `current_year` drives the skill-recency colour buckets in the template
    (current/aging/stale). Passed in so the comparison stays deterministic
    and doesn't need any candidate.* field.
    """
    return (
        render_template(
            "resume_detail.html",
            resume=resume,
            current_year=dt.date.today().year,
            revealed=revealed,
            error=error,
            # FU-4/D4: the one-shot anti-forgery token the reveal form posts
            # back, bound to THIS résumé id, so a cross-site auto-submit
            # cannot manufacture an audit row. Not minted at all once
            # revealed=True: the reveal form never renders again on this page
            # (see resume_detail.html — it's shown only for
            # `resume.blinded and not revealed`), so there is nothing left to
            # bind a fresh reveal token to.
            csrf_token=csrf.ensure_token(resume_id) if not revealed else "",
            # FU-8/ADR-026: a SECOND, independent one-shot token for whichever
            # of the withdraw/reinstate controls the template renders — same
            # résumé id, distinct action, so minting it never disturbs the
            # reveal token above.
            withdraw_csrf_token=csrf.ensure_token(resume_id, action="withdraw"),
            # SPONSOR §O2: a THIRD independent slot. Unlike withdraw/reinstate
            # (which are mutually exclusive on the page, so they can share
            # one), the work-authorization control renders ALONGSIDE
            # whichever of those is shown — sharing a slot would mean using
            # one control silently invalidated the other's token.
            work_auth_csrf_token=csrf.ensure_token(resume_id, action="work_auth"),
            # SPONSOR §O4 -- a FOURTH slot. The download button renders
            # alongside the reveal, withdraw and work-authorization controls,
            # so every one of them needs its own one-shot token: sharing a
            # slot would mean using one silently invalidated the others.
            document_csrf_token=csrf.ensure_token(resume_id, action="document"),
        ),
        status_code,
    )


@app.get("/resumes/<uuid:resume_id>")
def resume_detail(resume_id: UUID) -> Any:
    # CRITICAL redaction-boundary: any browser-supplied `?reveal=` query
    # string is deliberately never read/forwarded — `reveal` is always
    # False here, so a visitor cannot re-introduce de-anonymization by
    # editing the URL.
    try:
        resume = api_client.get_resume(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return _render_resume_detail(resume_id, resume, revealed=False)


@app.post("/resumes/<uuid:resume_id>/reparse")
def resume_reparse(resume_id: UUID) -> Any:
    """Re-queue a résumé parse that failed or came back degraded — the
    résumé side of ``reparse_job``.

    Guarded by the ORDINARY ``_csrf_gate`` page-token hook, deliberately NOT
    added to ``_CSRF_HOOK_EXEMPT_ENDPOINTS``: unlike reveal/withdraw/
    reinstate/work-authorization/document, this action carries no per-résumé
    one-shot token of its own (see the ``shortlist_work_authorization``
    docstring's 64-token budget for why a new one-shot slot per résumé per
    action does not scale) — the session-wide reusable page token is the
    right guard here.

    Error handling mirrors ``reparse_job`` exactly: ``Conflict`` re-renders
    the résumé page with the error and HTTP 409 (fetched blind, unrevealed —
    a 409 from this route is not itself a reveal); ``NotFound`` -> 404;
    ``BackendUnavailable`` -> the shared unavailable page; a stray
    ``BadRequest`` (e.g. a non-writer CAS session, ADR-033) -> its own status
    code rather than an unhandled 500."""
    # Optional return-to-the-table hint from a Candidates-tab row. Parsed as a
    # UUID before any API call; never a URL (no ``next``, ``back`` is a flag).
    job_id_raw = request.form.get("job_id") or ""
    back_job_id: UUID | None = None
    if job_id_raw:
        try:
            back_job_id = UUID(job_id_raw)
        except ValueError:
            abort(400)
    try:
        api_client.reparse_resume(resume_id)
    except api_client.Conflict as exc:
        try:
            resume = api_client.get_resume(resume_id)
        except api_client.NotFound:
            abort(404)
        except api_client.BackendUnavailable as unavail:
            return _unavailable(unavail)
        return _render_resume_detail(
            resume_id,
            resume,
            revealed=False,
            error=_format_error(exc.detail),
            status_code=409,
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    if back_job_id is not None and request.form.get("back") == "candidates":
        return redirect(_job_page_url(back_job_id))
    return redirect(url_for("resume_detail", resume_id=resume_id))


@app.post("/resumes/<uuid:resume_id>/replace")
def resume_replace(resume_id: UUID) -> Any:
    """Swap a résumé's file for a new one and re-parse, keeping the record.

    Guarded by the ordinary page-token ``_csrf_gate`` (NOT exempt). Consent is
    mandatory and checked here before any API call, exactly like the upload
    route; a missing consent or file re-renders the résumé page with 400."""
    consent = (request.form.get("consent_acknowledged") or "").strip().lower() == "true"
    upload = request.files.get("file")
    local_error: str | None = None
    if not consent:
        local_error = "You must confirm the candidate consented to this processing."
    elif upload is None or not upload.filename:
        local_error = "Select a résumé file to replace this one with."
    if local_error is not None or upload is None:
        return _render_resume_detail_refetched(resume_id, local_error, 400)
    file_part = (
        upload.filename or "upload",
        upload.read(),
        upload.content_type or "application/octet-stream",
    )
    cover_letter_raw = request.form.get("cover_letter_text")
    cover_letter_text = (
        cover_letter_raw[:_MAX_COVER_LETTER_CHARS] if cover_letter_raw else None
    )
    cover_upload = request.files.get("cover_letter_file")
    cover_letter_file: tuple[str, bytes, str] | None = None
    if cover_upload is not None and cover_upload.filename:
        cover_letter_file = (
            cover_upload.filename,
            cover_upload.read(),
            cover_upload.content_type or "application/octet-stream",
        )
    try:
        api_client.replace_resume(
            resume_id,
            file_part,
            consent_acknowledged=True,
            cover_letter_text=cover_letter_text,
            cover_letter_file=cover_letter_file,
        )
    except api_client.Conflict as exc:
        return _render_resume_detail_refetched(
            resume_id, _format_error(exc.detail), 409
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        if exc.status_code == 403:
            abort(403)
        return _render_resume_detail_refetched(
            resume_id, _format_error(exc.detail), 400
        )
    flash("Résumé file replaced; it is being re-parsed.")
    return redirect(url_for("resume_detail", resume_id=resume_id))


def _render_resume_detail_refetched(
    resume_id: UUID, error: str | None, status_code: int
) -> Any:
    """Re-fetch the résumé (blind, unrevealed) and re-render its page with an
    error; a vanished résumé is a 404, an outage the shared unavailable page."""
    try:
        resume = api_client.get_resume(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as unavail:
        return _unavailable(unavail)
    return _render_resume_detail(
        resume_id, resume, revealed=False, error=error, status_code=status_code
    )


@app.post("/resumes/<uuid:resume_id>/reveal")
def resume_reveal(resume_id: UUID) -> Any:
    """AUDITED de-anonymization (FU-1). Deliberately POST-only — a GET could be
    prefetched/link-crawled, but a reveal must be an explicit act. Calls the
    backend's audited reveal endpoint (which records who/what/when), then
    re-renders the résumé UN-blinded in place. Blind stays the default; this is
    the only path that surfaces identity.

    FU-4/D4: guarded by a session-bound one-shot CSRF token plus an
    ``Origin``/``Referer`` same-origin check. BOTH are evaluated BEFORE any call
    reaches the backend, so a rejected forgery attempt can never imply a
    ``reveal_audit`` row."""
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(resume_id, request.form.get(csrf.FORM_FIELD)):
        abort(403)
    # `context` records WHERE the reveal was triggered (shortlist card vs the
    # résumé page) in the audit row; defaults to the résumé page.
    context = (request.form.get("context") or "resume_detail").strip()[:64]
    try:
        resume = api_client.reveal_resume(resume_id, context=context)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # Security finding fix/auth-boundary-fails-open — the identical F4 gap
        # exists here too (a hiring_manager session now 403s on every reveal,
        # ADR-033 §4), out of the tester's original scope but fixed in the
        # same pass. See the F4 comment on transition_status above.
        abort(exc.status_code)
    return _render_resume_detail(resume_id, resume, revealed=True)


@app.post("/resumes/<uuid:resume_id>/withdraw")
def resume_withdraw(resume_id: UUID) -> Any:
    """AUDITED. Mirrors ``resume_reveal``'s guard shape exactly (FU-8/ADR-026):
    same-origin check first, then a one-shot CSRF token — this time scoped to
    ``action="withdraw"``, independent of the SAME résumé's reveal token —
    BOTH evaluated before any call reaches the backend, so a rejected forgery
    attempt can never imply a withdrawal audit row.

    **Returns the user to the page they acted on** (2026-08-20, reported from
    the live product). The shortlist card's form has posted
    ``context=shortlist`` since FU-8 and this route never read it, redirecting
    unconditionally to the résumé page — so withdrawing from the shortlist
    threw the user onto a different screen, and pressing Back served the
    browser's CACHED shortlist with the candidate still on it. The withdrawal
    had worked every time; only the destination was wrong, which is
    indistinguishable from "withdraw does nothing" at the keyboard.

    ``job_id`` is the return address, and it is attacker-controllable form
    input: it is parsed as a ``UUID`` and the URL is built server-side with
    ``url_for``, never echoed into a ``Location`` header, so there is no open
    redirect here. Anything unparseable degrades to the résumé page."""
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(
        resume_id, request.form.get(csrf.FORM_FIELD), action="withdraw"
    ):
        abort(403)
    reason = (request.form.get("reason") or "").strip() or None
    try:
        api_client.withdraw_resume(resume_id, reason=reason)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the F4 comment on transition_status above.
        abort(exc.status_code)
    if (request.form.get("context") or "").strip() == "shortlist":
        try:
            job_id = UUID((request.form.get("job_id") or "").strip())
        except ValueError:
            pass
        else:
            return redirect(url_for("job_shortlist", job_id=job_id))
    return redirect(url_for("resume_detail", resume_id=resume_id))


@app.post("/admin/jobs/sync")
def admin_taleo_sync() -> Any:
    """Trigger the Taleo job import by hand (ADR-046).

    Guarded by the page CSRF token via the global ``_csrf_gate`` hook — this
    route is deliberately NOT in the exemption set, because unlike reveal and
    download it acts on no particular résumé, so there is no per-subject
    one-shot token to mint. The session-wide page token is the right control
    for a session-wide action.

    The backend decides everything that matters: admin-session-only, and
    whether ``TALEO_ENABLED`` permits a run at all. This hop adds no second
    copy of either rule — it only reports what happened, since a button that
    silently does nothing when the flag is off is indistinguishable from a
    broken one.
    """
    try:
        api_client.trigger_taleo_sync()
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    flash(
        "Taleo sync queued. If the source is disabled (TALEO_ENABLED=false, "
        "the default) the run will record 'skipped' and make no outbound "
        "request — see ADR-046."
    )
    return redirect(url_for("index"))


@app.post("/resumes/<uuid:resume_id>/document")
def resume_document(resume_id: UUID) -> Any:
    """AUDITED. Streams the candidate's source résumé or cover letter back to
    the browser as a download (sponsor 2026-09-02 §O4).

    Same guard shape as ``resume_reveal`` and for the same reason: fetching
    the file discloses identity outright, so it is a reveal by another route.
    Same-origin check first, then a one-shot CSRF token in its own
    ``action="document"`` slot — both before anything reaches the backend, so
    a rejected forgery can never produce the audit row OR the disclosure.

    **POST, so it cannot be an ``href``.** That is the whole point: a link is
    prefetchable, and a speculative fetch by a browser, link scanner or mail
    client would write an audit row naming somebody who never clicked and pull
    candidate PII into a cache. The template renders a submit button instead.

    Headers are passed through from the backend rather than re-derived here.
    The backend already chose the filename (from the résumé id, never the
    candidate-supplied one) and the media type; a second opinion at this hop
    could disagree with the audit row that justified the download.
    """
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(
        resume_id, request.form.get(csrf.FORM_FIELD), action="document"
    ):
        abort(403)
    kind = (request.form.get("kind") or "resume").strip()
    if kind not in ("resume", "cover_letter"):
        abort(400)
    try:
        body, media_type, disposition = api_client.download_document(
            resume_id, kind=kind
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return Response(
        body,
        mimetype=media_type,
        headers={
            "Content-Disposition": disposition
            or f'attachment; filename="{kind}-{resume_id}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/resumes/<uuid:resume_id>/work-authorization")
def resume_work_authorization(resume_id: UUID) -> Any:
    """AUDITED. Records the candidate's Canadian work-authorization
    declaration (sponsor 2026-09-02 §O2).

    Same guard shape as ``resume_withdraw`` — same-origin check first, then a
    one-shot CSRF token in its OWN ``action="work_auth"`` slot, both evaluated
    before anything reaches the backend, so a rejected forgery can never imply
    a declaration audit row. Its own slot rather than sharing withdraw's:
    the résumé page renders both controls at the same time, so sharing would
    make using one invalidate the other.

    The status is NOT validated here beyond being non-empty — the backend's
    ``WorkAuthorizationRequest`` is the single place the legal values live, and
    a bad value comes back as a 422 that this route surfaces. A second copy of
    the enum in the frontend is exactly how the two silently diverge.
    """
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(
        resume_id, request.form.get(csrf.FORM_FIELD), action="work_auth"
    ):
        abort(403)
    status = (request.form.get("status") or "").strip()
    if not status:
        abort(400)
    note = (request.form.get("note") or "").strip() or None
    try:
        api_client.set_work_authorization(resume_id, status=status, note=note)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the F4 comment on transition_status above.
        abort(exc.status_code)
    # Return the user to the page they acted on — the same lesson
    # ``resume_withdraw`` learned from the live product on 2026-08-20. ``job_id``
    # is attacker-controllable form input, so it is parsed as a UUID and the URL
    # is built server-side with ``url_for``, never echoed into a Location header.
    if (request.form.get("context") or "").strip() == "shortlist":
        try:
            job_id = UUID((request.form.get("job_id") or "").strip())
        except ValueError:
            pass
        else:
            return redirect(url_for("job_shortlist", job_id=job_id))
    return redirect(url_for("resume_detail", resume_id=resume_id))


@app.post("/jobs/<uuid:job_id>/shortlist/<uuid:resume_id>/work-authorization")
def shortlist_work_authorization(job_id: UUID, resume_id: UUID) -> Any:
    """AUDITED. The shortlist card's OWN declaration control — "the current
    location (on shortlist only) is not enough, because the declaration is a
    critical eval parameter" (sponsor 2026-09-02 §O2 follow-on).

    **Deliberately a SEPARATE route from ``resume_work_authorization``, and
    deliberately guarded by the ORDINARY ``_csrf_gate`` hook (the session-
    wide, reusable page token), not the one-shot per-résumé mechanism.**
    Two constraints rule out reusing the résumé page's route/token as-is:

    1. ``test_exempt_routes_still_reject_a_page_token`` pins that
       ``resume_work_authorization`` must NOT accept the page token — it is
       exempt from this hook precisely because its one-shot token is
       strictly stronger, and accepting the weaker page token there would be
       a downgrade.
    2. A shortlist renders up to 50 cards (``match_coarse_k``). Minting a
       THIRD one-shot slot per card (alongside reveal + withdraw) was
       measured against the real cap (``MAX_TOKENS_PER_SESSION = 64``,
       FIFO): 3 slots x 22 cards already evicts the earliest reveal tokens,
       and by 32 cards every reveal token is dead. Raising the cap is
       foreclosed by the cookie-ceiling test. The page token costs NOTHING
       per card — every card renders the SAME reusable value — so this
       route intentionally takes that weaker-but-adequate control instead,
       on a NEW route rather than weakening the résumé page's existing one.

    ``job_id``/``resume_id`` both live in the URL (unlike the résumé page's
    route, which needs ``context``/``job_id`` hidden fields to know where to
    redirect back to), so the card form carries no hidden fields beyond the
    page token and the chosen status.
    """
    status = (request.form.get("status") or "").strip()
    if not status:
        abort(400)
    try:
        api_client.set_work_authorization(resume_id, status=status, note=None)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        abort(exc.status_code)
    return redirect(url_for("job_shortlist", job_id=job_id))


@app.post("/resumes/<uuid:resume_id>/reinstate")
def resume_reinstate(resume_id: UUID) -> Any:
    """AUDITED. Same guard shape as ``resume_withdraw`` (shares the
    ``action="withdraw"`` CSRF slot — the résumé-detail page renders exactly
    ONE of the withdraw/reinstate controls at a time, so they never contend
    for the same slot in practice)."""
    if not csrf.same_origin(request):
        abort(403)
    if not csrf.verify_and_consume(
        resume_id, request.form.get(csrf.FORM_FIELD), action="withdraw"
    ):
        abort(403)
    try:
        api_client.reinstate_resume(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the F4 comment on transition_status above.
        abort(exc.status_code)
    return redirect(url_for("resume_detail", resume_id=resume_id))


@app.get("/jobs/<uuid:job_id>/resume-status")
def resume_status_widget(job_id: UUID) -> Any:
    """HTMX fragment (ADR-026 decision 5) — the per-job résumé status
    breakdown widget. Lazy-loaded: the main ``job_detail`` render never calls
    ``get_resume_status_breakdown`` itself, only this dedicated fragment
    route does."""
    try:
        breakdown = api_client.get_resume_status_breakdown(job_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "resume_status_breakdown.html", job_id=job_id, breakdown=breakdown
    )


@app.get("/resumes/<uuid:resume_id>/match-results")
def resume_match_results(resume_id: UUID) -> Any:
    # Full-page view of the (candidate→jobs) reverse match. No redaction on this
    # path (ADR-012 §4 — the caller owns the résumé; jobs are not PII), so no
    # `reveal` kwarg is ever passed. Renders the pollable cards fragment so an
    # in-flight run keeps filling in as ranked jobs land.
    try:
        results = api_client.get_match_results(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "match_results.html",
        resume_id=resume_id,
        results=results,
        attempt=0,
        max_attempts=_MAX_MATCH_POLL_ATTEMPTS,
    )


@app.post("/resumes/<uuid:resume_id>/match-jobs")
def resume_match_jobs(resume_id: UUID) -> Any:
    """Enqueue the reverse-match job, then return the pollable match-results
    fragment. POST-only: a side-effecting trigger must never be a prefetchable
    GET. ``reverse_match_job`` runs asynchronously on the backend, so the
    fragment comes back empty → it shows "Finding matching jobs…" and keeps its
    ``hx-trigger`` until the ranked jobs appear (mirrors ``generate_shortlist``)."""
    try:
        api_client.trigger_reverse_match(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    except api_client.BadRequest as exc:
        # See the F4 comment on transition_status above.
        abort(exc.status_code)
    return _render_match_cards(resume_id)


@app.get("/resumes/<uuid:resume_id>/match-results-cards")
def resume_match_results_cards(resume_id: UUID) -> Any:
    """HTMX poll fragment (mirrors ``shortlist_cards``). While the reverse-match
    read is still empty AND the run is not yet done it renders "Finding matching
    jobs…" AND keeps its ``hx-trigger`` so the browser re-polls every 3s; once
    ranked jobs exist it renders them WITHOUT the trigger, so polling stops. A
    bounded ``attempt`` counter (clamped server-side) stops the poll after
    ``_MAX_MATCH_POLL_ATTEMPTS`` with a give-up message, so a run that never
    lands doesn't poll forever."""
    attempt = request.args.get("attempt", default=0, type=int) or 0
    attempt = max(0, min(attempt, _MAX_MATCH_POLL_ATTEMPTS))
    return _render_match_cards(resume_id, attempt=attempt)


def _render_match_cards(resume_id: UUID, *, attempt: int = 0) -> Any:
    # No redaction on this path (ADR-012 §4): the caller owns the résumé and
    # jobs are not PII, so real job titles/departments are shown here — this is
    # correct, unlike the blind shortlist. No `reveal` kwarg is ever passed.
    try:
        results = api_client.get_match_results(resume_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "match_results_cards.html",
        resume_id=resume_id,
        results=results,
        attempt=attempt,
        max_attempts=_MAX_MATCH_POLL_ATTEMPTS,
    )


_EXPORT_FORMATS: tuple[api_client.ExportFormat, ...] = ("csv", "evidence-csv", "json")


def _validated_export_format(raw: str | None) -> api_client.ExportFormat:
    """Validate a browser-supplied ``?format=`` against the allowed set,
    falling back to ``"csv"`` for a missing/unknown value. Never raises."""
    for candidate in _EXPORT_FORMATS:
        if raw == candidate:
            return candidate
    return "csv"


@app.get("/jobs/<uuid:job_id>/shortlist/export")
def shortlist_export(job_id: UUID) -> Any:
    """Server-side export proxy. Streams the backend response body straight
    through and preserves ``Content-Disposition``, without ever exposing the
    backend ``X-API-Key`` (attached only on the outbound leg by
    ``api_client.build_client``) to the browser — only the content type,
    disposition and body are copied onto the Flask response.

    Reads ``?format=`` from the query string and validates it against the
    allowed set, falling back to ``"csv"`` for a missing/unknown value
    (never raises). A browser-supplied ``?reveal=`` is deliberately never
    read or forwarded — exports stay anonymized (``reveal=False`` default)."""
    export_format = _validated_export_format(request.args.get("format"))
    try:
        backend_resp = api_client.export_shortlist(job_id, format=export_format)
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)

    headers: dict[str, str] = {}
    content_disposition = backend_resp.headers.get("content-disposition")
    if content_disposition is not None:
        headers["Content-Disposition"] = content_disposition
    return Response(
        backend_resp.content,
        status=backend_resp.status_code,
        content_type=backend_resp.headers.get(
            "content-type", "application/octet-stream"
        ),
        headers=headers,
    )


@app.get("/admin/users")
def admin_users() -> Any:
    """user-admin-roles slice 7 — the admin-only user roster + role-assignment
    page. Gated by :func:`_require_admin_page`; ``BackendUnavailable`` maps to
    the shared 503 error page."""
    _require_admin_page()
    try:
        users = api_client.list_users()
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return render_template(
        "admin_users.html", users=users, roles=_ASSIGNABLE_ROLES, error=None
    )


@app.post("/admin/users/<uuid:user_id>/job-page-preview")
def admin_set_user_job_page_preview(user_id: UUID) -> Any:
    """S1a — turn the new job page preview on or off for one user. The form
    field ``enabled`` must be exactly ``true`` or ``false`` (else 400, no API
    call). A backend 403/422 re-renders the roster with the status and message."""
    _require_admin_page()
    raw = request.form.get("enabled")
    if raw not in ("true", "false"):
        abort(400)
    try:
        api_client.set_user_job_page_preview(user_id, raw == "true")
    except api_client.NotFound:
        abort(404)
    except api_client.BadRequest as exc:
        try:
            users = api_client.list_users()
        except api_client.BackendUnavailable as unavail:
            return _unavailable(unavail)
        status = 403 if exc.status_code == 403 else 400
        return (
            render_template(
                "admin_users.html",
                users=users,
                roles=_ASSIGNABLE_ROLES,
                error=_format_error(exc.detail),
            ),
            status,
        )
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("admin_users"))


@app.get("/audit")
def audit_log() -> Any:
    """Phase 1.4 / ADR-036 — the auditor's view of the access record.

    **This page is why the auditor role existed but could not be used.** Until
    now the application had no read path to ``audit_log`` at all — not a route,
    not a service function — so producing the access record meant an engineer
    running SQL against production by hand. That is what ROADMAP guardrail 2's
    "an auditor account cannot do its job" referred to.

    Read-only by construction: there is no write control on this surface and no
    backend write route it could call. ``details`` arrives already
    allowlist-filtered by the backend (``audit_service.redact_audit_details``) —
    this page renders what it is given and redacts nothing itself, so the
    boundary has exactly one implementation rather than two that can disagree.
    """
    _require_audit_page()
    action = (request.args.get("action") or "").strip() or None
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        offset = 0
    return _render_audit_page(action=action, offset=offset)


def _render_audit_page(
    *,
    action: str | None,
    offset: int,
    revealed_id: str | None = None,
    revealed_details: Any = None,
    error: str | None = None,
    status: int = 200,
) -> Any:
    """Render the access record, optionally with ONE row's withheld value
    un-masked (D1 = option C).

    Factored out of :func:`audit_log` so the reveal POST comes back to the same
    view of the record — same filter, same page — instead of bouncing an
    auditor three pages deep back to the top to read one value. The revealed
    payload is passed per-request and never persisted: a reload re-masks it,
    because one audited read should not silently entitle every later page load.
    """
    try:
        entries = api_client.list_audit_log(
            limit=_AUDIT_PAGE_SIZE, offset=offset, action=action
        )
    except api_client.BadRequest:
        # The backend re-checks the session role and 403s independently of the
        # page gate above; surface it as a 403 rather than an unhandled 500
        # (the F4 lesson from fix/auth-boundary-fails-open).
        abort(403)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return (
        render_template(
            "audit_log.html",
            entries=entries,
            action=action or "",
            offset=offset,
            page_size=_AUDIT_PAGE_SIZE,
            actions=_AUDIT_ACTIONS,
            withheld=_AUDIT_WITHHELD_MARKER,
            revealed_id=revealed_id,
            revealed_details=revealed_details,
            error=error,
            current_year=dt.date.today().year,
        ),
        status,
    )


@app.post("/audit/<uuid:audit_id>/reveal")
def audit_reveal_detail(audit_id: UUID) -> Any:
    """D1 = option C — ask the backend to disclose one withheld value, and
    render it in place.

    **This page does not know which actions are revealable, deliberately.** It
    offers the control wherever the backend withheld something and lets
    ``audit_service.is_revealable_action`` fail-close, so the disclosure rule
    has exactly one implementation instead of two that drift apart — the
    ROADMAP A7 shape, where a rule lives in prose in two places and nothing
    reconciles them. A refusal comes back as a message on the page.

    The reveal happens ONLY here, never on a GET: pagination and filtering must
    not manufacture audit rows for reads nobody performed. One click, one
    recorded read.
    """
    _require_audit_page()
    action = (request.form.get("action") or "").strip() or None
    try:
        offset = max(0, int(request.form.get("offset") or 0))
    except ValueError:
        offset = 0
    try:
        revealed = api_client.reveal_audit_detail(audit_id)
    except api_client.NotFound:
        abort(404)
    except api_client.BadRequest as exc:
        return _render_audit_page(
            action=action,
            offset=offset,
            error=_format_error(exc.detail)
            or "That value cannot be revealed from this page.",
            status=403,
        )
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return _render_audit_page(
        action=action,
        offset=offset,
        revealed_id=str(revealed.get("id") or audit_id),
        revealed_details=revealed.get("details"),
    )


@app.post("/admin/users/<uuid:user_id>/role")
def admin_set_user_role(user_id: UUID) -> Any:
    """user-admin-roles slice 7 — assign a new role to a user. A backend 409
    (last-admin lockout) re-renders ``admin_users.html`` with a friendly
    message instead of redirecting; ``NotFound``/``BackendUnavailable`` map to
    404/503 respectively."""
    _require_admin_page()
    role = (request.form.get("role") or "").strip()
    try:
        api_client.set_user_role(user_id, role)
    except api_client.Conflict as exc:
        try:
            users = api_client.list_users()
        except api_client.BackendUnavailable as unavail:
            return _unavailable(unavail)
        return (
            render_template(
                "admin_users.html",
                users=users,
                roles=_ASSIGNABLE_ROLES,
                error=_format_error(exc.detail),
            ),
            409,
        )
    except api_client.NotFound:
        abort(404)
    except api_client.BackendUnavailable as exc:
        return _unavailable(exc)
    return redirect(url_for("admin_users"))
