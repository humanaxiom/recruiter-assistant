"""Résumé upload/list/get + reverse-match subresource routes (Phase 6).

Reverse-match (``POST /resumes/{id}/match-jobs`` / ``GET
/resumes/{id}/match-results``) lives here as a subresource of this module
(the plan-of-record default), not a standalone ``routes/matching.py``.

**FU-4 (RBAC).** Authorization is PER ROUTE. Blind reads (list + get one) are
open to all four roles; upload and the reverse-match subresource are
admin/recruiter. ``POST /resumes/{id}/reveal`` is admin/recruiter ONLY and
deliberately NARROWER than ``GET /resumes/{id}``: an auditor may read a résumé
in blind form (D2) but may never un-blind one.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from arq.connections import ArqRedis
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)

from src.api.deps import (
    _DEV_ADMIN_SENTINEL_ID,
    Role,
    actor_fields_from_user,
    get_arq,
    log_auditor_read,
    require_role,
    require_session_role,
    resolve_user,
    scoped_user_id_or_403,
)
from src.errors import FileRejectedError, NotFoundError
from src.models.pool import Db
from src.pipeline.parsing.extract import extract_text
from src.schemas.auth import User
from src.schemas.matching import JobMatchResultOut
from src.schemas.resumes import (
    ResumeListItem,
    ResumeOut,
    ResumeReparseAllOut,
    ResumeReparseOut,
    ResumeStatusBreakdown,
    ResumeUploadResult,
    WithdrawRequest,
    WorkAuthorizationRequest,
)
from src.services import (
    audit_service,
    bulk_ingest_service,
    candidate_roster_service,
    resume_ingest_service,
    resume_service,
    # FU-5 slice 8 (ADR-019 §6): no longer CALLED from this module — the
    # reveal route now writes `audit_log` via `audit_service` instead. KEPT
    # (not deleted): `reveal_audit`/`reveal_service` stay read-only per
    # ADR-019 §6's migration posture, and tests assert this module's
    # `reveal_service.record_reveal` is never awaited on the reveal path any
    # more (proving the cutover, not merely assuming it) — see
    # tests/unit/test_route_reveal.py.
    reveal_service,  # noqa: F401
    shortlist_service,
)
from src.services.zip_upload import _MAX_ZIP_ENTRIES, ZipRejected
from src.storage.blob_store import BlobStore, get_blob_store

router = APIRouter()

# Résumé writes + the reverse-match subresource (a recruiter-workflow action
# that fans out LLM work, not a read).
_RESUME_WRITERS: tuple[Role, ...] = (Role.ADMIN, Role.RECRUITER)
# Blind reads — every role (D2: an auditor gets the same blind reads as a
# hiring manager).
_RESUME_READERS: tuple[Role, ...] = tuple(Role)
# The audited un-blind. Named separately from ``_RESUME_WRITERS`` even though
# the members currently coincide: this set must never be widened by a
# copy-paste from the read set on the sibling routes around it.
_REVEALERS: tuple[Role, ...] = (Role.ADMIN, Role.RECRUITER)

# Cap the number of files in a single multipart batch (memory-exhaustion
# guard): each accepted file is read fully into memory, so an unbounded batch
# is a DoS vector. Kept consistent with the zip-expansion entry cap so a raw
# multi-file upload and a zipped batch are bounded identically.
_MAX_UPLOAD_FILES = _MAX_ZIP_ENTRIES


@router.post(
    "/jobs/{job_id}/resumes",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def upload_resumes(
    job_id: UUID,
    db: Db,
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    arq: Annotated[ArqRedis, Depends(get_arq)],
    user: Annotated[User | None, Depends(resolve_user)],
    files: Annotated[list[UploadFile], File()],
    consent_acknowledged: Annotated[str, Form()],
    cover_letter_text: Annotated[str | None, Form()] = None,
    cover_letter_file: Annotated[UploadFile | None, File()] = None,
    pairing_manifest: Annotated[UploadFile | None, File()] = None,
) -> list[ResumeUploadResult]:
    """Multipart upload: one or more résumé files, OR one entry ending
    ``.zip`` which is expanded and merged into the same accepted/rejected
    accounting. A zip containing a path-traversal or over-cap entry rejects
    the WHOLE request (4xx) — nothing at all is enqueued, not even the valid
    entries alongside it. ``parse_resume`` is enqueued ONCE PER ACCEPTED
    résumé, after the upload's own transaction has committed.
    """
    # Reject an oversized batch on COUNT FIRST — before any body is read into
    # memory or expanded — so a flood of files cannot exhaust memory.
    if len(files) > _MAX_UPLOAD_FILES:
        raise FileRejectedError(
            f"upload has {len(files)} files; the per-request cap is "
            f"{_MAX_UPLOAD_FILES}",
            count=len(files),
        )

    uploads = [(f.filename or "upload", await f.read()) for f in files]
    manifest_bytes = (
        await pairing_manifest.read() if pairing_manifest is not None else None
    )
    cover_file: tuple[str, bytes] | None = None
    if cover_letter_file is not None:
        cover_file = (
            cover_letter_file.filename or "cover_letter",
            await cover_letter_file.read(),
        )

    try:
        results = await resume_ingest_service.ingest_files(
            db,
            blob_store,
            job_id=job_id,
            files=uploads,
            manifest_bytes=manifest_bytes,
            consent_acknowledged=consent_acknowledged.strip().lower() == "true",
            uploaded_by=user.cas_username if user is not None else None,
            cover_letter_text=cover_letter_text,
            cover_letter_file=cover_file,
            extract=extract_text,
        )
    except ZipRejected as exc:
        # A ``manifest.json`` zipped WITH the résumés trips the zip
        # allowlist (json isn't an accepted résumé extension). Surface
        # the fix, not the generic "disallowed extension" message.
        detail = str(exc)
        if ".json" in detail.lower():
            detail = (
                "upload the pairing manifest as its own field, not "
                "inside the résumé zip"
            )
        raise HTTPException(status_code=400, detail=detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    for r in results:
        if r.outcome == "accepted" and r.resume_id is not None:
            await arq.enqueue_job("parse_resume", str(r.resume_id))

    return results


@router.post(
    "/jobs/{job_id}/candidate-roster",
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def upload_candidate_roster(
    job_id: UUID,
    db: Db,
    user: Annotated[User | None, Depends(resolve_user)],
    file: Annotated[UploadFile, File()],
) -> candidate_roster_service.RosterReconciliationReport:
    """Reconcile a Taleo "All Candidates" export against this job's résumés
    (Sponsor Requirements PR2 slice 2).

    Same writer/session-role gate as ``upload_resumes`` — a roster import is
    a batch of the same kind of write (audited screening declarations
    against real people), not a read. Size-capped by
    ``bulk_ingest_service.parse_candidate_csv``'s own
    ``_MAX_MANIFEST_BYTES`` guard, which raises ``ManifestError`` (422)
    before any résumé is touched — the same trust boundary every other CSV
    import in this module reuses, rather than a second bare literal here.
    """
    blob = await file.read()
    rows = bulk_ingest_service.parse_candidate_csv(blob)
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    return await candidate_roster_service.reconcile_candidate_roster(
        db,
        job_id,
        rows,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )


@router.get("/jobs/{job_id}/resumes")
async def list_resumes(
    job_id: UUID,
    db: Db,
    role: Annotated[Role, Depends(require_role(*_RESUME_READERS))],
    user: Annotated[User | None, Depends(resolve_user)],
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[ResumeListItem]:
    """FU-6 slice 6 (ADR-020 §3/§4) — row-scoped for a hiring_manager SESSION
    (not the key role — see ``scoped_user_id_or_403``'s docstring for why),
    unscoped (``user_id=None``) for admin/recruiter/auditor. An unassigned or
    nonexistent job both surface as 200 + an empty list (never 404) — this
    is a LIST subresource, matching its pre-existing behaviour for a
    genuinely nonexistent ``job_id``."""
    user_id = await scoped_user_id_or_403(user, role)
    return await resume_service.list_for_job(
        db, job_id=job_id, limit=limit, offset=offset, user_id=user_id
    )


@router.get("/resumes/{resume_id}")
async def get_resume(
    resume_id: UUID,
    db: Db,
    role: Annotated[Role, Depends(require_role(*_RESUME_READERS))],
    user: Annotated[User | None, Depends(resolve_user)],
) -> ResumeOut:
    """Redaction happens INSIDE ``resume_service.get_one`` (ADR-006 §4) — the
    route never re-queries raw, so the blind-review boundary always applies.

    FU-4/D3: there is NO ``reveal`` query parameter here any more, per ADR-016's
    own decision that "reveal is an explicit, POST-only, audited action". A
    caller appending ``?reveal=true`` gets FastAPI's ordinary ignore-unknown-
    query-params behaviour and a fully blind response — this route has no code
    path left capable of un-blinding. ``POST /resumes/{id}/reveal`` is the only
    un-blinding path.

    FU-6 slice 6 (ADR-020 §3/§5) — row-scoped for a hiring_manager SESSION;
    an unassigned or nonexistent résumé both surface as 404 (never 403) via
    ``resume_service.get_one``'s ``NotFoundError``.

    FU-6 slice 8 (ADR-020 §6) — a real auditor session's successful read is
    itself logged (``log_auditor_read``), AFTER the service call resolves
    (so a 404 writes no row) and before the response returns."""
    user_id = await scoped_user_id_or_403(user, role)
    resume = await resume_service.get_one(db, resume_id, user_id=user_id)
    await log_auditor_read(
        db, user, action="read_resume", subject_type="resume", subject_id=resume_id
    )
    return resume


_EXISTS_SQL = "SELECT id FROM resumes WHERE id = $1"

# FU-6 slice 6 (ADR-020 §3/§5) — the scoped visibility probe used by
# ``reveal_resume`` BEFORE any audit write/decrypt, mirroring
# ``resume_service._RESUME_ASSIGNEE_EXISTS_SQL`` but issued directly against
# ``db`` here (not through ``resume_service.get_one``) so the probe never
# decrypts anything.
_EXISTS_SCOPED_SQL = (
    "SELECT id FROM resumes WHERE id = $1 AND EXISTS ("
    "SELECT 1 FROM job_assignees WHERE job_assignees.job_id = resumes.job_id "
    "AND job_assignees.user_id = $2)"
)


@router.post(
    "/resumes/{resume_id}/reveal",
    dependencies=[Depends(require_session_role(*_REVEALERS))],
)
async def reveal_resume(
    resume_id: UUID,
    db: Db,
    role: Annotated[Role, Depends(require_role(*_REVEALERS))],
    user: Annotated[User | None, Depends(resolve_user)],
    context: Annotated[str | None, Query(max_length=64)] = None,
) -> ResumeOut:
    """AUDITED de-anonymization. Records exactly one ``audit_log`` row, then
    returns the UN-blinded résumé.

    **FU-5 slice 8 (ADR-019 §6/§7/§10b) — the reveal -> ``audit_log`` cutover,
    plus the human-attribution gate.** This route no longer writes
    ``reveal_audit`` (via ``reveal_service.record_reveal``) at all — see
    ``src.services.audit_service.record_audit``. Three cases, entirely
    determined by the identity :func:`resolve_user` resolves (no separate
    ``settings.cas_enabled`` read needed here — the dependency already
    encodes it):

    1. No identity resolves at all (``user is None`` — CAS enabled, no live
       session) -> 403, immediately, BEFORE the existence probe. This is
       deliberate: probing existence first would let an unauthenticated
       caller distinguish "resume exists" (403) from "resume missing" (404)
       — a existence oracle on a résumé collection that should require a
       human session to query at all. Checking the human gate first means an
       unauthenticated caller always gets the same 403 regardless of whether
       ``resume_id`` is real.
    2. A real human session resolves (``user.id`` is a real ``users`` row) ->
       ``actor_kind='user'``, keyed on ``user.id``.
    3. The synthetic dev-anonymous identity resolves (``resolve_user``'s
       auth-disabled fallback, ``user.id == _DEV_ADMIN_SENTINEL_ID`` — ADR-019
       §10b) -> ``actor_kind='service'`` / ``actor_service='dev-anonymous'``.
       Never ``actor_kind='user'`` against the sentinel id: it is not a real
       ``users`` row and would violate ``audit_log.actor_user_id``'s FK.

    Since FU-4/D3 removed the ``reveal`` query parameter from ``GET
    /resumes/{id}``, this is the ONLY un-blinding path in the API —
    restricted to admin/recruiter, and the role check runs as a dependency
    so a disallowed caller is rejected BEFORE the human gate, the existence
    probe, the audit write, or any decryption.

    ADR-016's ordering guarantee, restated ADR-019 §7: the audit row is
    written — and, via ``audit_service.record_audit``'s bare (non-
    transaction-wrapped) ``execute``, autocommitted — BEFORE the decrypting
    read (``resume_service.get_one(..., reveal=True)``), so a crash during
    decryption never leaves an un-audited reveal.

    **FU-6 slice 6 (ADR-020 §3/§5) — row-scoping for a hiring_manager
    SESSION, inserted BETWEEN the human gate and the audit write.**
    ``_REVEALERS`` (the API-KEY role gate) is unchanged; scoping targets the
    "shared browser key" case ADR-020 §3/§4 documents — the Flask viewer
    presents one shared ``recruiter`` key for every human, so only the CAS
    session's resolved ``user.role`` (via ``scoped_user_id_or_403``) can
    still confine such a caller to their own assigned jobs. The full order is
    now: human-gate -> scoping-404 -> audit -> decrypt. A résumé under a job
    the caller is not assigned to 404s exactly like a genuinely nonexistent
    résumé (ADR-020 §5) — NO audit row is written and NO decryption occurs
    for a blocked reveal; the scoped existence probe
    (``_EXISTS_SCOPED_SQL``) runs in place of the unscoped one and never
    itself decrypts anything."""
    if user is None:
        raise HTTPException(
            status_code=403,
            detail="reveal requires an attributable human session",
        )

    user_id = await scoped_user_id_or_403(user, role)

    if user_id is None:
        exists = await db.fetchval(_EXISTS_SQL, resume_id)
    else:
        exists = await db.fetchval(_EXISTS_SCOPED_SQL, resume_id, user_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    if user.id == _DEV_ADMIN_SENTINEL_ID:
        await audit_service.record_audit(
            db,
            actor_kind="service",
            actor_user_id=None,
            actor_service=user.cas_username,
            action="reveal",
            subject_type="resume",
            subject_id=resume_id,
            context=context,
        )
    else:
        await audit_service.record_audit(
            db,
            actor_kind="user",
            actor_user_id=user.id,
            actor_service=None,
            action="reveal",
            subject_type="resume",
            subject_id=resume_id,
            context=context,
        )

    return await resume_service.get_one(db, resume_id, reveal=True, user_id=user_id)


# ── withdrawal lifecycle (ADR-026, FU-8) ─────────────────────────────────────


@router.post(
    "/resumes/{resume_id}/withdraw",
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def withdraw_resume(
    resume_id: UUID,
    db: Db,
    user: Annotated[User | None, Depends(resolve_user)],
    body: WithdrawRequest,
) -> ResumeOut:
    """Exclude a résumé from ranking without deleting it. Idempotent (the
    service guards on ``withdrawn_at``); a nonexistent id 404s via the
    service's ``NotFoundError``. The response goes back through
    ``resume_service.get_one`` — the same redaction boundary every other read
    uses (ADR-006 §4) — never a raw re-query."""
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    await resume_service.withdraw_resume(
        db,
        resume_id,
        reason=body.reason,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )
    return await resume_service.get_one(db, resume_id)


@router.post(
    "/resumes/{resume_id}/reinstate",
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def reinstate_resume(
    resume_id: UUID,
    db: Db,
    request: Request,
    user: Annotated[User | None, Depends(resolve_user)],
) -> ResumeOut:
    """Re-enter a withdrawn résumé into the ranking pool (REPLAYS its stored
    embeddings — never re-embeds; ADR-026 decision 1). Symmetric with
    ``withdraw``: idempotent, admin/recruiter only, response via
    ``resume_service.get_one``'s redaction boundary.

    Only a payload newer than the row's last reset is replayed. When there is
    none and the row is cleanly parsed, the service resets it for a re-parse
    and, once that has committed, calls back here to enqueue ``parse_resume``.
    The arq pool is fetched only in that rare case (``get_arq`` directly, not
    as a dependency), so an ordinary reinstate never needs Redis.
    """
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)

    async def _enqueue_parse(rid: UUID) -> None:
        await get_arq(request).enqueue_job("parse_resume", str(rid))

    await resume_service.reinstate_resume(
        db,
        resume_id,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
        enqueue_parse=_enqueue_parse,
    )
    return await resume_service.get_one(db, resume_id)


@router.post(
    "/resumes/{resume_id}/document",
    dependencies=[
        Depends(require_role(*_REVEALERS)),
        Depends(require_session_role(*_REVEALERS)),
    ],
    response_class=Response,
)
async def download_resume_document(
    resume_id: UUID,
    db: Db,
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    role: Annotated[Role, Depends(require_role(*_REVEALERS))],
    user: Annotated[User | None, Depends(resolve_user)],
    kind: Annotated[Literal["resume", "cover_letter"], Query()] = "resume",
) -> Response:
    """Serve the candidate's source document (sponsor 2026-09-02 §O4).

    The first route in this product that returns a raw candidate document —
    résumés and cover letters have been written to ``BlobStore`` since Phase 6
    and never served — which makes it the first new PII-egress surface since
    the pilot went live.

    **Gated as a REVEAL, not as a read.** ``_REVEALERS`` rather than
    ``_RESUME_READERS``: the file's content discloses identity outright,
    whatever the job's blind setting says, so the authority to fetch it is the
    authority to un-blind. Both the API-key role and the CAS session role are
    checked, because the Flask viewer presents one shared recruiter key for
    every human (ADR-020 §3/§4) and only the session can confine a caller.

    **POST, and this is the decision most likely to look wrong.** A download
    wants to be an ``href``, and an ``href`` is prefetchable — browsers, link
    scanners and mail clients follow GETs speculatively. Each such fetch would
    write an audit row attributing a disclosure to somebody who never clicked,
    and pull candidate PII into a cache. ``POST /resumes/{id}/reveal`` is
    POST-only for exactly this reason; a route that hands over the whole
    document has no weaker claim on it.

    **Ordering, inherited from reveal** (ADR-016 §7, ADR-020 §5): human gate,
    then the scoped existence probe, then the audit row, then the blob read.
    A caller denied by row scoping 404s exactly like one asking about a
    nonexistent résumé, writes no audit row, and causes no disclosure.

    ``Content-Disposition: attachment`` on every response, with a filename
    derived from the résumé id rather than the candidate-supplied one. Serving
    a document inline would let a crafted upload render in the browser's origin;
    ``attachment`` makes the browser save it instead.
    """
    if user is None:
        raise HTTPException(
            status_code=403,
            detail="downloading a candidate document requires an attributable "
            "human session",
        )
    user_id = await scoped_user_id_or_403(user, role)
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)

    doc = await resume_service.read_document(
        db,
        blob_store,
        resume_id,
        kind=kind,
        user_id=user_id,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )
    return Response(
        content=doc.data,
        media_type=doc.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{doc.filename}"',
            # Belt and braces on top of `attachment`: a document served with a
            # sniffable body can still be re-typed by a browser heuristic.
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/resumes/{resume_id}/work-authorization",
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def set_resume_work_authorization(
    resume_id: UUID,
    db: Db,
    user: Annotated[User | None, Depends(resolve_user)],
    body: WorkAuthorizationRequest,
) -> ResumeOut:
    """Record the candidate's Canadian work-authorization declaration
    (sponsor 2026-09-02 §O2).

    POST, writer-only and session-role enforced — the same guards
    ``withdraw`` carries, because it is the same kind of act: an audited,
    reversible, adverse decision about a real person. Idempotent (the service
    guards on the current value); a nonexistent id 404s via the service's
    ``NotFoundError``. The response goes back through ``resume_service.get_one``
    — the same redaction boundary every other read uses (ADR-006 §4) — never a
    raw re-query.

    Setting ``unknown`` is a first-class correction, not a degenerate case: a
    mis-set ``not_eligible`` is precisely the mistake a human has to be able to
    undo, and it is audited like any other declaration.
    """
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    await resume_service.set_work_authorization(
        db,
        resume_id,
        status=body.status,
        note=body.note,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )
    return await resume_service.get_one(db, resume_id)


@router.get(
    "/jobs/{job_id}/resume-status",
    dependencies=[Depends(require_role(*_RESUME_READERS))],
)
async def resume_status(job_id: UUID, db: Db) -> ResumeStatusBreakdown:
    """Per-job résumé status breakdown (ADR-026 decision 5) — readable by every
    role via the key alone. It is a job-level aggregate count (not per-résumé
    data), so unlike the list/get reads it is NOT row-scoped to a
    hiring_manager's assigned jobs — a hiring_manager key with no CAS session
    still gets the breakdown, never a 403."""
    return await resume_service.status_breakdown(db, job_id)


# ── reverse-match subresource ────────────────────────────────────────────────


@router.post(
    "/resumes/{resume_id}/match-jobs",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def trigger_reverse_match(
    resume_id: UUID,
    db: Db,
    arq: Annotated[ArqRedis, Depends(get_arq)],
) -> dict[str, str]:
    """A lightweight existence probe (not a full ``resume_service.get_one``
    PII decrypt) BEFORE enqueueing anything — a nonexistent id 404s and
    nothing is enqueued."""
    exists = await db.fetchval(_EXISTS_SQL, resume_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))
    await arq.enqueue_job("reverse_match_job", str(resume_id))
    return {"resume_id": str(resume_id), "status": "enqueued"}


@router.get(
    "/resumes/{resume_id}/match-results",
    dependencies=[Depends(require_role(*_RESUME_WRITERS))],
)
async def get_match_results(resume_id: UUID, db: Db) -> JobMatchResultOut:
    """No redaction on this path — the caller already owns the résumé, so
    there is no blind-review boundary to enforce here (unlike ``GET
    /resumes/{id}`` itself)."""
    return await shortlist_service.get_reverse_match_result(db, resume_id)


@router.post(
    "/resumes/{resume_id}/reparse",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def reparse_resume(
    resume_id: UUID,
    db: Db,
    arq: Annotated[ArqRedis, Depends(get_arq)],
    user: Annotated[User | None, Depends(resolve_user)],
) -> ResumeReparseOut:
    """Re-enqueue ``parse_resume`` for a failed or parsed résumé — the
    résumé side of ``jobs.reparse_job``.

    **Why this exists.** On the DTO's real bundle (2026-09-19) 4 of 19 résumé
    parses failed: 1 degraded (the skills-pass empty-content fallback) and 3
    abandoned by the stalled-parse reconciler. The only recovery was
    re-upload. ROADMAP §5 recorded the gap: "No ``POST /resumes/{id}/reparse``
    route — a degraded résumé cannot be recovered without re-upload."

    **Eligibility lives in ``resume_service.reset_for_reparse``, not here** —
    any non-withdrawn ``parsed`` or ``failed`` row; never withdrawn, never
    already in flight (``uploaded``/``parsing`` — the reconciler
    owns stalls). The reset happens BEFORE the enqueue, deliberately: the
    reverse order races a fast worker into wiping its own fresh failure (the
    same race ``job_service.clear_parse_failure`` guards against).

    On ineligibility we re-fetch the résumé (its own ``NotFoundError`` 404s,
    exactly as ``get_resume`` does) purely to pick a plain, state-specific 409
    reason — the reset itself never distinguishes WHY it declined.
    """
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    ok = await resume_service.reset_for_reparse(
        db,
        resume_id,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )
    if not ok:
        resume = await resume_service.get_one(db, resume_id)
        if resume.withdrawn_at is not None:
            reason = "résumé is withdrawn — reinstate it first"
        elif resume.status in ("uploaded", "parsing"):
            reason = "a parse is already queued or running"
        else:
            reason = "résumé changed state concurrently; retry"
        raise HTTPException(status_code=409, detail=reason)
    await arq.enqueue_job("parse_resume", str(resume_id))
    return ResumeReparseOut(id=resume_id, status="queued")


async def _read_capped(upload: UploadFile) -> bytes:
    """Read an upload, but never more than the cap plus one byte.

    ``await upload.read()`` pulls the WHOLE body into memory before any size
    check runs (security review F2). One byte past the cap is enough to know
    the file is oversize, so refuse with 413 without reading the rest.
    """
    cap = resume_service.MAX_UPLOAD_BYTES
    data = await upload.read(cap + 1)
    if len(data) > cap:
        raise FileRejectedError(f"file is larger than the {cap}-byte cap")
    return data


@router.post(
    "/resumes/{resume_id}/replace",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def replace_resume(
    resume_id: UUID,
    db: Db,
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    arq: Annotated[ArqRedis, Depends(get_arq)],
    user: Annotated[User | None, Depends(resolve_user)],
    file: Annotated[UploadFile, File()],
    consent_acknowledged: Annotated[str, Form()],
    cover_letter_file: Annotated[UploadFile | None, File()] = None,
    cover_letter_text: Annotated[str | None, Form()] = None,
) -> ResumeReparseOut:
    """Swap a résumé's file for a new one and re-parse it, keeping the record
    (name, roster flags, consent, history). All validation, refusal and
    clean-up rules live in ``resume_service.replace_resume_file``; the parse is
    enqueued only after the swap has committed.
    """
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    cover_file: tuple[str, bytes] | None = None
    if cover_letter_file is not None:
        cover_file = (
            cover_letter_file.filename or "cover_letter",
            await _read_capped(cover_letter_file),
        )
    try:
        await resume_service.replace_resume_file(
            db,
            blob_store,
            resume_id,
            file=(file.filename or "upload", await _read_capped(file)),
            consent_acknowledged=consent_acknowledged.strip().lower() == "true",
            cover_letter_file=cover_file,
            cover_letter_text=cover_letter_text,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await arq.enqueue_job("parse_resume", str(resume_id))
    return ResumeReparseOut(id=resume_id, status="queued")


@router.post(
    "/jobs/{job_id}/resumes/reparse-all",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_role(*_RESUME_WRITERS)),
        Depends(require_session_role(*_RESUME_WRITERS)),
    ],
)
async def reparse_all_resumes(
    job_id: UUID,
    db: Db,
    arq: Annotated[ArqRedis, Depends(get_arq)],
    user: Annotated[User | None, Depends(resolve_user)],
) -> ResumeReparseAllOut:
    """Queue a re-parse of every eligible résumé in a job.

    **Lazy.** The route only stamps ``reparse_requested_at``
    (``resume_service.stamp_reparse_all``); status, the old parse and its graph
    projection are untouched, so the candidates keep ranking on their old
    content until a worker picks each row up and runs the S1 reset itself
    (``parse_resume(id, True)``). The route therefore never calls
    ``reset_for_reparse``. No fixed arq ``_job_id``: a duplicate-suppressing id
    would silently drop the retry of a row whose first job is still inside the
    result TTL.
    """
    actor_kind, actor_user_id, actor_service = actor_fields_from_user(user)
    result = await resume_service.stamp_reparse_all(
        db,
        job_id,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
    )
    for resume_id in result.queued_ids:
        await arq.enqueue_job("parse_resume", str(resume_id), True)
    return ResumeReparseAllOut(
        queued=len(result.queued_ids),
        skipped_in_flight=result.skipped_in_flight,
        skipped_withdrawn=result.skipped_withdrawn,
        skipped_already_queued=result.skipped_already_queued,
    )


__all__ = ["router"]
