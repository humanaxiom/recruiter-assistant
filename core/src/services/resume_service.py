"""Résumé write-back — the worker's half of the résumé lifecycle.

Phase 3 ports ONLY the worker write-back trio from hris
``apps/api/src/api/services/resume_service.py``: ``encrypt_pii_via_session``,
``record_parsed`` and ``record_parse_failure``. Upload/validation
(``store_uploaded_blob``, ``detect_mime``, ``FileRejected``) is Phase 6 and the
read side (``list_for_job``, ``get_one``, ``reveal_identity``, ``_blind_parsed``)
is Phase 5 (redaction) — none of it is on the parse path.

``record_parsed`` carries the same optimistic-concurrency guard as the job
variant, widened to the two non-terminal résumé states: the UPDATE applies only
while the row is still ``status IN ('uploaded', 'parsing')``. A résumé that was
deleted, already parsed, or already failed under us yields 0 rows, we return
``False``, and the caller (``parse_resume``) returns ``"stale"`` WITHOUT
enqueueing an outbox row.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import asyncpg

from src.errors import ConflictError, FileRejectedError, NotFoundError
from src.pipeline.parsing import (
    MIME_DOCX,
    MIME_PDF,
    MIME_RTF,
    MIME_TXT,
    UnsupportedMimeError,
)
from src.schemas.resumes import (
    CandidateInfo,
    CoverLetterParsed,
    ResumeListItem,
    ResumeOut,
    ResumeParsed,
    ResumeStatusBreakdown,
    ResumeUploadResult,
    WorkAuthorization,
)
from src.services import DbConn, audit_service, combined_export, outbox_service
from src.services import pii as pii_service
from src.services.bulk_ingest_service import basename_lower
from src.services.pii import set_pii_key
from src.services.redaction import (
    blind_label_map,
    is_foreign_location,
    redact_text,
    redacted_filename,
)
from src.storage.blob_store import BlobStore

logger = logging.getLogger(__name__)

_MAX_REASON_CHARS = 1000

# Matches src/pipeline/parsing/extract.py's per-document cap — the upload
# boundary must not accept anything the extractor would reject anyway.
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# Public name for the route layer, which caps what it READS to this + 1.
MAX_UPLOAD_BYTES = _MAX_UPLOAD_BYTES

_EXT_MIME: dict[str, str] = {
    "pdf": MIME_PDF,
    "docx": MIME_DOCX,
    "rtf": MIME_RTF,
    "txt": MIME_TXT,
}
_MIME_EXT: dict[str, str] = {v: k for k, v in _EXT_MIME.items()}

# (candidate_name_enc, candidate_email_enc, candidate_phone_enc, email_hash)
EncryptedPii = tuple[bytes | None, bytes | None, bytes | None, str | None]

_RECORD_PARSED_SQL = """
UPDATE resumes SET
    parsed = $2::jsonb,
    candidate_name = $3,
    candidate_email = $4,
    candidate_phone = $5,
    candidate_email_hash = $6,
    cover_letter_parsed = $7::jsonb,
    status = 'parsed',
    parsed_at = $8,
    failure_reason = NULL
WHERE id = $1 AND status IN ('uploaded', 'parsing')
"""

_RECORD_FAILURE_SQL = """
UPDATE resumes SET
    status = 'failed',
    failure_reason = $2
WHERE id = $1 AND status IN ('uploaded', 'parsing')
"""

# FU-7 (ADR-021 §3): the guarded WHERE clause is `status = 'uploaded'` ONLY —
# never `('uploaded', 'parsing')` — a row already 'parsing' (a retry) matches
# zero rows and is a normal, non-error outcome (see `claim_parsing`'s
# docstring); a TERMINAL row ('parsed'/'failed') must never be silently
# reopened by a stray/duplicate enqueue.
_CLAIM_PARSING_SQL = (
    "UPDATE resumes SET status = 'parsing' WHERE id = $1 AND status = 'uploaded'"
)


_RESET_FOR_REPARSE_SQL = """
UPDATE resumes SET
    status = 'uploaded',
    failure_reason = NULL,
    parsed = NULL,
    parsed_at = NULL,
    reconcile_attempts = 0,
    reparse_requested_at = now()
WHERE id = $1
  AND withdrawn_at IS NULL
  AND status IN ('parsed', 'failed')
RETURNING id
"""


async def reset_for_reparse(
    conn: DbConn,
    resume_id: UUID,
    *,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> bool:
    """Reset a résumé to ``'uploaded'`` so ``parse_resume`` can retry it.

    True iff the row was eligible and reset. Eligible = any non-withdrawn
    ``parsed`` or ``failed`` row (PO 2026-12-07: a clean parse is regenerable
    too); never withdrawn, never ``uploaded``/``parsing`` (already in flight —
    the reconciler owns stalls, not this route).

    The reset, a PII-free ``reparse_resume`` audit row and a
    ``resume.unprojected`` outbox event commit in ONE transaction, so a
    regenerated résumé cannot linger in Neo4j's recall set with its old
    content while the new parse runs. A refused reset writes nothing.

    Reset happens BEFORE enqueue, deliberately — the same race
    ``job_service.clear_parse_failure`` guards against: enqueueing first risks
    a fast worker finishing and being immediately wiped by this reset.
    ``parsed`` is nulled so the stale degraded fallback is never displayed as
    current while the retry runs. ``reconcile_attempts`` resets to 0 so the
    reconciler's give-up cap starts fresh rather than inheriting the count
    from the row's earlier, unrelated failure run. ``reparse_requested_at``
    gives the retry its OWN 30-minute stall grace (see
    ``worker.reconcile._SELECT_STALLED``'s ``GREATEST(...)`` expression) —
    without it, an old ``uploaded_at`` would make the reconciler treat a
    brand-new re-parse as already stalled and double-enqueue it.

    Candidate name/email-hash columns and the roster's work-authorization/
    internal flags are deliberately KEPT — they are recruiter/roster facts,
    not parse output, and a successful re-parse overwrites the name/hash
    anyway.
    """
    async with conn.transaction():
        row = await conn.fetchrow(_RESET_FOR_REPARSE_SQL, resume_id)
        if row is None:
            return False
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="reparse_resume",
            subject_type="resume",
            subject_id=resume_id,
        )
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=resume_id,
            event_type="resume.unprojected",
            payload={},
        )
    return True


# Un-queue a still-parsed row whose lazy regenerate the worker refused. The
# reconciler never selects a ``parsed`` row, so a stamp left behind would read
# "re-parse queued" forever and make every later Re-parse all skip the row as
# already queued. Resetting the stamp to ``parsed_at`` makes it "not queued".
_CLEAR_REPARSE_STAMP_SQL = (
    "UPDATE resumes SET reparse_requested_at = parsed_at "
    "WHERE id = $1 AND status = 'parsed' AND reparse_requested_at > parsed_at"
)


async def clear_reparse_stamp(conn: DbConn, resume_id: UUID) -> bool:
    """Clear a lazy Re-parse all stamp on a row that is still ``parsed``.

    Called by the worker when ``reset_for_reparse`` refused (the row was
    withdrawn after the route stamped it). A row that is in flight or failed
    is left alone: those states have their own owner (the parse itself or the
    reconciler). Returns whether a stamp was cleared.
    """
    result = await conn.execute(_CLEAR_REPARSE_STAMP_SQL, resume_id)
    return bool(result.endswith(" 1"))


@dataclass(frozen=True)
class ReparseAllResult:
    """Outcome of :func:`stamp_reparse_all`: the ids to enqueue plus counts of
    the rows deliberately left alone."""

    queued_ids: list[UUID]
    skipped_in_flight: int
    skipped_withdrawn: int
    skipped_already_queued: int


# Stamp-and-return in ONE statement. The CTE locks the eligible rows
# (``FOR UPDATE``, id-ordered so two concurrent batches cannot deadlock) and
# the UPDATE touches ONLY ``reparse_requested_at``: status, the old parse and
# its projection stay exactly as they were until the worker picks the row up
# and runs ``reset_for_reparse`` (lazy reset). "Already queued" is a PARSED row
# stamped after its parse; a failed row is always eligible.
_STAMP_REPARSE_ALL_SQL = """
WITH eligible AS (
    SELECT id FROM resumes
    WHERE job_id = $1
      AND withdrawn_at IS NULL
      AND status IN ('parsed', 'failed')
      -- COALESCE: a never-re-parsed row has a NULL stamp, and NOT (NULL) would
      -- silently drop it from the batch.
      AND NOT (
          status = 'parsed'
          AND COALESCE(
              reparse_requested_at > COALESCE(parsed_at, '-infinity'::timestamptz),
              false
          )
      )
    ORDER BY id
    FOR UPDATE
)
UPDATE resumes SET reparse_requested_at = now()
WHERE id IN (SELECT id FROM eligible)
RETURNING id
"""

# Everything of the job NOT stamped above, bucketed by the skip precedence:
# withdrawn beats everything, then uploaded/parsing is in flight, and any
# non-withdrawn parsed row that was not stamped can only be already queued.
_REPARSE_ALL_SKIPS_SQL = """
SELECT
    count(*) FILTER (WHERE withdrawn_at IS NOT NULL) AS withdrawn,
    count(*) FILTER (
        WHERE withdrawn_at IS NULL AND status IN ('uploaded', 'parsing')
    ) AS in_flight,
    count(*) FILTER (
        WHERE withdrawn_at IS NULL AND status = 'parsed'
    ) AS already_queued
FROM resumes
WHERE job_id = $1 AND id <> ALL($2::uuid[])
"""


async def stamp_reparse_all(
    conn: DbConn,
    job_id: UUID,
    *,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> ReparseAllResult:
    """Mark every eligible résumé of ``job_id`` as wanting a re-parse.

    Lazy: only ``reparse_requested_at`` is stamped, so a queued row keeps its
    status, its old parse and its graph projection (it keeps ranking) until the
    worker's ``parse_resume(id, True)`` runs the S1 reset. One transaction:
    the stamp, the skip counts and ONE counts-only ``reparse_all_resumes``
    audit row (subject = the job). No outbox row, no status change.

    Raises ``NotFoundError`` for an unknown job.
    """
    async with conn.transaction():
        if await conn.fetchval(_JOB_EXISTS_SQL, job_id) is None:
            raise NotFoundError(f"job {job_id} not found", job_id=str(job_id))
        stamped = await conn.fetch(_STAMP_REPARSE_ALL_SQL, job_id)
        queued_ids: list[UUID] = [r["id"] for r in stamped]
        skips = await conn.fetchrow(_REPARSE_ALL_SKIPS_SQL, job_id, queued_ids)
        if skips is None:  # pragma: no cover - an aggregate always yields a row
            raise RuntimeError("reparse-all skip count returned no row")
        result = ReparseAllResult(
            queued_ids=queued_ids,
            skipped_in_flight=int(skips["in_flight"]),
            skipped_withdrawn=int(skips["withdrawn"]),
            skipped_already_queued=int(skips["already_queued"]),
        )
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="reparse_all_resumes",
            subject_type="job",
            subject_id=job_id,
            details={
                "queued": len(queued_ids),
                "skipped_in_flight": result.skipped_in_flight,
                "skipped_withdrawn": result.skipped_withdrawn,
                "skipped_already_queued": result.skipped_already_queued,
            },
        )
    return result


async def encrypt_pii_via_session(
    conn: DbConn, candidate: CandidateInfo
) -> EncryptedPii:
    """Encrypt the candidate's PII and derive the lookup hash.

    ``set_pii_key`` runs EXACTLY ONCE and STRICTLY FIRST: ``set_config`` is
    transaction-scoped, so it has to land before any ``current_setting()`` read
    in the same transaction — every ``encrypt`` below is such a read. The caller
    MUST already be inside ``async with conn.transaction():``.

    The email hash is computed in Python and stays PLAINTEXT — it is the
    subject-access lookup key, not a secret.
    """
    await pii_service.set_pii_key(conn)
    return (
        await pii_service.encrypt(conn, candidate.name),
        await pii_service.encrypt(conn, candidate.email),
        await pii_service.encrypt(conn, candidate.phone),
        pii_service.email_hash(candidate.email),
    )


async def record_parsed(
    conn: DbConn,
    resume_id: UUID,
    parsed: ResumeParsed,
    pii: EncryptedPii,
    cover_letter_parsed: CoverLetterParsed | None,
    parsed_at: dt.datetime,
) -> bool:
    """Write the LLM extraction + the encrypted PII back onto the résumé row.

    ``parsed`` already carries ``chunks`` and ``cover_letter_chunks``;
    ``cover_letter_parsed`` is the separate cover-letter extraction, or ``None``
    when there is no cover letter (or its parse failed — a non-fatal path).

    Returns ``True`` when the UPDATE applied, ``False`` when the row was no
    longer in ('uploaded', 'parsing') — see the module docstring.
    """
    name_enc, email_enc, phone_enc, email_hash = pii
    result = await conn.execute(
        _RECORD_PARSED_SQL,
        resume_id,
        json.dumps(parsed.model_dump()),
        name_enc,
        email_enc,
        phone_enc,
        email_hash,
        json.dumps(cover_letter_parsed.model_dump()) if cover_letter_parsed else None,
        parsed_at,
    )
    applied = result.endswith(" 1")
    if not applied:
        logger.info("resume.record_parsed.stale resume_id=%s", resume_id)
    return applied


async def claim_parsing(conn: DbConn, resume_id: UUID) -> bool:
    """Flip the résumé row ``uploaded`` -> ``parsing`` at task start (FU-7,
    ADR-021 §3) — BEFORE any blob I/O, so a worker crash mid-parse leaves the
    row observably ``'parsing'``, never silently stuck at ``'uploaded'``
    forever.

    Returns ``True`` iff THIS call flipped the row (a first entry). Returns
    ``False`` on a RETRY (the row is already ``'parsing'`` — 0 rows matched)
    or on a row already in a terminal state (``'parsed'``/``'failed'``); the
    caller must NOT branch on the result — it is for logging only, never
    control flow (a retry proceeds exactly like a fresh claim).
    """
    result = await conn.execute(_CLAIM_PARSING_SQL, resume_id)
    return result.endswith(" 1")


async def record_parse_failure(conn: DbConn, resume_id: UUID, reason: str) -> None:
    """Mark the résumé failed and surface why. Terminal — no retry."""
    await conn.execute(_RECORD_FAILURE_SQL, resume_id, reason[:_MAX_REASON_CHARS])
    logger.warning(
        "resume.parse_failed resume_id=%s reason=%s", resume_id, reason[:200]
    )


# ── upload / validation (Phase 6) ────────────────────────────────────────────


def detect_mime(filename: str, data: bytes) -> str:
    """Sniff the real mime type from MAGIC BYTES and cross-check it against
    the filename's extension. Raises ``UnsupportedMimeError`` (the SAME
    exception ``extract_text`` raises, so callers have one type to catch) on
    an unsupported extension OR a extension/content mismatch (a
    ``.pdf``-named file whose bytes are actually a DOCX zip)."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    expected = _EXT_MIME.get(ext)
    if expected is None:
        raise UnsupportedMimeError(f"unsupported file extension: {filename!r}")
    actual = _sniff_mime(data)
    if actual != expected:
        raise UnsupportedMimeError(
            f"file {filename!r} has extension {ext!r} but its content sniffs "
            f"as {actual!r}, not {expected!r}"
        )
    return expected


def _sniff_mime(data: bytes) -> str:
    if data.startswith(b"%PDF"):
        return MIME_PDF
    if data.startswith(b"PK\x03\x04"):
        return MIME_DOCX
    if data.lstrip().startswith(rb"{\rtf"):
        return MIME_RTF
    return MIME_TXT


_JOB_EXISTS_SQL = "SELECT id FROM jobs WHERE id = $1"

_DEDUP_SQL = "SELECT id FROM resumes WHERE job_id = $1 AND sha256 = $2"

_INSERT_UPLOADED_SQL = """
INSERT INTO resumes (
    id, job_id, blob_key, original_filename, mime_type, file_size_bytes,
    sha256, consent_acknowledged, uploaded_by, cover_letter_text,
    cover_letter_blob_key
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
"""


def _validate_cover_letter_file(
    cover_letter_file: tuple[str, bytes],
) -> tuple[str, bytes, str]:
    """Validate a cover-letter file (empty / oversize / mime) and mint its
    server-generated ``cover_letters/{uuid4()}.{ext}`` blob key. Raises
    ``ValueError`` on any rejection so the caller fails loud (never swallowed
    into a "rejected" résumé row). Returns ``(blob_key, bytes, mime)`` — the
    blob write itself is deferred to INSIDE the caller's transaction."""
    cl_name, cl_bytes = cover_letter_file
    if len(cl_bytes) == 0:
        raise ValueError("cover letter file is empty")
    if len(cl_bytes) > _MAX_UPLOAD_BYTES:
        raise ValueError(
            f"cover letter file is {len(cl_bytes)} bytes; the cap is "
            f"{_MAX_UPLOAD_BYTES}"
        )
    try:
        cl_mime = detect_mime(cl_name, cl_bytes)
    except UnsupportedMimeError as exc:
        raise ValueError(f"unsupported cover letter file: {exc}") from exc
    return f"cover_letters/{uuid4()}.{_MIME_EXT[cl_mime]}", cl_bytes, cl_mime


async def upload_resumes(
    conn: DbConn,
    blob_store: BlobStore,
    *,
    job_id: UUID,
    files: list[tuple[str, bytes]],
    consent_acknowledged: bool,
    uploaded_by: str | None = None,
    cover_letter_file: tuple[str, bytes] | None = None,
    cover_letter_text: str | None = None,
    cover_letter_map: dict[str, tuple[str, bytes]] | None = None,
    warnings_map: dict[str, list[str]] | None = None,
) -> list[ResumeUploadResult]:
    """Validate + persist a batch of résumé files.

    ``consent_acknowledged=False`` raises ``ValueError`` immediately, before
    touching the blob store or the connection at all (one flag for the whole
    batch, not per file). Every other rejection (oversize, empty, unsupported
    mime, sha256 duplicate) yields a per-file ``ResumeUploadResult`` row and
    does not abort the rest of the batch.

    The blob key is ALWAYS server-generated (``resumes/{uuid4()}.{ext}``) —
    the same ``uuid4()`` also backs the inserted row's primary key, so a
    caller can enqueue the parse task without a second DB round trip. A
    pasted ``cover_letter_text`` is encrypted (via ``pii_service.set_pii_key``
    + ``pii_service.encrypt``, called through the ``pii_service`` module
    object so it stays monkeypatchable) inside the SAME transaction as the
    résumé row insert(s) — a failure there (e.g. an unset PII_KEY) propagates
    uncaught, never swallowed into a "rejected" row.

    ``cover_letter_map`` (FU-3 Slice 2, ADDITIVE) maps ``basename_lower(résumé
    filename)`` → the cover ``(filename, bytes)`` paired to THAT résumé; each
    such cover is validated + stored as its OWN distinct ``cover_letters/``
    blob keyed on that résumé's row (inside the transaction, per SEC#7). When
    the map is empty the singular ``cover_letter_file`` path applies unchanged.
    ``warnings_map`` (same key) carries non-fatal pairing notes surfaced on the
    result row.
    """
    if not consent_acknowledged:
        raise ValueError(
            "consent_acknowledged must be true before any résumé upload I/O"
        )

    # Backend-robustness fix (diagnosed live): a job_id with no matching
    # `jobs` row must be rejected here, BEFORE any blob write or résumé
    # INSERT is attempted — otherwise the INSERT's `resumes_job_id_fkey`
    # trips a raw `asyncpg.exceptions.ForeignKeyViolationError` that
    # surfaces as an unhandled 500 at the route layer. This mirrors the
    # existence-check convention already used elsewhere (job_service.get_job,
    # resumes.py's own `_EXISTS_SQL`) rather than catching the FK violation
    # itself, so the contract has no dependency on the driver's exception
    # type or message text.
    job_exists = await conn.fetchval(_JOB_EXISTS_SQL, job_id)
    if job_exists is None:
        raise NotFoundError(f"job {job_id} not found", job_id=str(job_id))

    cover_map = cover_letter_map or {}
    warn_map = warnings_map or {}

    # A file-attached cover letter is stored as a blob (like the résumé itself)
    # and its key set on the row; the worker's `_parse_cover_letter` extracts +
    # LLM-parses it at parse time from `cover_letter_blob_key` — the same
    # deferred path a pasted `cover_letter_text` takes, and non-fatal to the
    # résumé parse. Validated + size-capped here so a bad cover letter fails
    # loud at upload rather than silently later. Validate up front (fail fast,
    # before opening a transaction), but defer the blob write to INSIDE the
    # transaction below so its orphan-on-rollback window matches the résumé
    # blobs'.
    singular_cover_payload: tuple[str, bytes, str] | None = None
    if cover_letter_file is not None:
        singular_cover_payload = _validate_cover_letter_file(cover_letter_file)

    results: list[ResumeUploadResult] = []

    async with conn.transaction():
        singular_cover_key: str | None = None
        if singular_cover_payload is not None:
            k, b, m = singular_cover_payload
            await blob_store.put(k, b, content_type=m)
            singular_cover_key = k
        encrypted_cover: bytes | None = None
        if cover_letter_text is not None:
            await pii_service.set_pii_key(conn)
            encrypted_cover = await pii_service.encrypt(conn, cover_letter_text)

        for filename, data in files:
            row_key = basename_lower(filename)
            row_warnings = list(warn_map.get(row_key, []))
            if len(data) == 0:
                results.append(
                    ResumeUploadResult(
                        original_filename=filename,
                        outcome="rejected",
                        reason="file is empty",
                        warnings=row_warnings,
                    )
                )
                continue
            if len(data) > _MAX_UPLOAD_BYTES:
                results.append(
                    ResumeUploadResult(
                        original_filename=filename,
                        outcome="rejected",
                        reason=(
                            f"file is {len(data)} bytes; the cap is "
                            f"{_MAX_UPLOAD_BYTES}"
                        ),
                        warnings=row_warnings,
                    )
                )
                continue

            try:
                mime = detect_mime(filename, data)
            except UnsupportedMimeError as exc:
                results.append(
                    ResumeUploadResult(
                        original_filename=filename,
                        outcome="rejected",
                        reason=str(exc),
                        warnings=row_warnings,
                    )
                )
                continue

            sha = hashlib.sha256(data).hexdigest()
            dup_id = await conn.fetchval(_DEDUP_SQL, job_id, sha)
            if dup_id is not None:
                results.append(
                    ResumeUploadResult(
                        original_filename=filename,
                        outcome="duplicate",
                        resume_id=dup_id,
                        warnings=row_warnings,
                    )
                )
                continue

            # A per-résumé paired cover (FU-3) takes precedence over the batch
            # singular cover; each gets its OWN distinct blob key on THIS row.
            row_cover_key = singular_cover_key
            cover_letter_filename: str | None = None
            paired_cover = cover_map.get(row_key)
            if paired_cover is not None:
                cb_key, cb_bytes, cb_mime = _validate_cover_letter_file(paired_cover)
                await blob_store.put(cb_key, cb_bytes, content_type=cb_mime)
                row_cover_key = cb_key
                cover_letter_filename = paired_cover[0]

            resume_id = uuid4()
            blob_key = f"resumes/{resume_id}.{_MIME_EXT[mime]}"
            await blob_store.put(blob_key, data, content_type=mime)
            await conn.execute(
                _INSERT_UPLOADED_SQL,
                resume_id,
                job_id,
                blob_key,
                filename,
                mime,
                len(data),
                sha,
                consent_acknowledged,
                uploaded_by,
                encrypted_cover,
                row_cover_key,
            )
            results.append(
                ResumeUploadResult(
                    original_filename=filename,
                    outcome="accepted",
                    resume_id=resume_id,
                    cover_letter_filename=cover_letter_filename,
                    warnings=row_warnings,
                )
            )

    return results


# ── read (Phase 5) ─────────────────────────────────────────────────────────

_LIST_SQL_BASE = (
    "SELECT id, original_filename, status, uploaded_at, parsed_at, "
    "pgp_sym_decrypt(candidate_name, current_setting('app.pii_key')) "
    "AS candidate_name, "
    # Feature 2: surface whether a cover letter is attached (blob or pasted
    # text) so the list can badge it. Cheap boolean, no PII.
    "(cover_letter_blob_key IS NOT NULL OR cover_letter_text IS NOT NULL) "
    "AS has_cover_letter, "
    # ADR-026 (FU-8): the withdrawal lifecycle pair — NOT PII, no redaction.
    "withdrawn_at, withdrawal_reason, "
    # FU-7 §4 / ADR-030: the degraded flag, read from the parsed jsonb. A
    # pre-feature / never-parsed row (parsed IS NULL or no key) COALESCEs to
    # false. NOT PII — surfaces in the list even under blind review.
    "COALESCE((parsed->>'degraded')::bool, false) AS degraded, "
    # SPONSOR §O2 — the screening declaration. NOT PII (it is an attribute, not
    # an identifier) and NOT redacted: it must stay visible under blind review,
    # or the trailing band on the shortlist has no explanation the reviewer can
    # see. NOT NULL DEFAULT 'unknown' in the DDL, so no COALESCE is needed.
    "work_authorization, "
    # S4: a parsed row whose re-parse was requested after it last parsed. The
    # OUTER COALESCE is essential: a NULL stamp makes the comparison NULL.
    # A withdrawn row is never queued: nothing will run for it (the worker
    # refuses a withdrawn regenerate).
    "COALESCE(status = 'parsed' AND withdrawn_at IS NULL AND "
    "reparse_requested_at > "
    "COALESCE(parsed_at, '-infinity'::timestamptz), false) AS reparse_queued "
    "FROM resumes WHERE job_id = $1"
)

# FU-6 slice 6 (ADR-020 §3) — the row-scoping predicate, keyed on
# ``resumes.job_id`` (résumés have no assignee column of their own; scoping
# rides the job they belong to). Mirrors ``job_service._JOB_ASSIGNEE_EXISTS_SQL``.
_RESUME_ASSIGNEE_EXISTS_SQL = (
    "EXISTS (SELECT 1 FROM job_assignees "
    "WHERE job_assignees.job_id = resumes.job_id "
    "AND job_assignees.user_id = ${n})"
)

_GET_SQL = """
SELECT id, job_id, original_filename, mime_type, file_size_bytes, sha256,
    pgp_sym_decrypt(candidate_name, current_setting('app.pii_key')) AS c_name,
    pgp_sym_decrypt(candidate_email, current_setting('app.pii_key')) AS c_email,
    pgp_sym_decrypt(candidate_phone, current_setting('app.pii_key')) AS c_phone,
    pgp_sym_decrypt(cover_letter_text, current_setting('app.pii_key')) AS cl_text,
    cover_letter_parsed,
    candidate_email_hash, parsed, status, uploaded_by, uploaded_at,
    parsed_at, failure_reason, consent_acknowledged,
    withdrawn_at, withdrawal_reason,
    -- SPONSOR 2026-09-02 §O2. NOT PII (an attribute, not an identifier) and
    -- deliberately NOT redacted on the blind path below: hiding it would make
    -- the shortlist's trailing band unexplainable to the very reviewer who has
    -- to be able to correct it.
    work_authorization
FROM resumes WHERE id = $1
"""

_BLIND_CHECK_SQL = (
    "SELECT j.blind_review FROM jobs j "
    "JOIN resumes r ON r.job_id = j.id WHERE r.id = $1"
)


async def list_for_job(
    conn: DbConn,
    *,
    job_id: UUID,
    limit: int = 100,
    offset: int = 0,
    user_id: UUID | None = None,
) -> list[ResumeListItem]:
    """List résumés for a job. Under blind review the candidate name is masked
    to ``None`` — NOT a pseudonym: a résumé list has no rank to build one from
    (unlike the shortlist, which always carries a rank).

    FU-6 slice 6 (ADR-020 §3/§4) — ``user_id`` row-scopes the list to a
    hiring_manager's assigned jobs via an ``EXISTS`` predicate against
    ``job_assignees``, keyed on ``resumes.job_id`` (résumés carry no assignee
    column of their own). ``None`` (the default) leaves the SQL byte-
    identical to before this slice for unscoped callers (admin/recruiter/
    auditor). An unassigned/nonexistent ``job_id`` yields an empty list —
    never a 404 — matching this route's pre-existing behaviour for a
    genuinely nonexistent job (ADR-020 §5).
    """
    blind = await conn.fetchval("SELECT blind_review FROM jobs WHERE id = $1", job_id)
    args: list[Any] = [job_id]
    query = _LIST_SQL_BASE
    if user_id is not None:
        args.append(user_id)
        query += f" AND {_RESUME_ASSIGNEE_EXISTS_SQL.format(n=len(args))}"
    args.append(limit)
    query += f" ORDER BY uploaded_at DESC LIMIT ${len(args)}"
    args.append(offset)
    query += f" OFFSET ${len(args)}"
    async with conn.transaction():
        await set_pii_key(conn)
        rows = await conn.fetch(query, *args)
    return [
        ResumeListItem(
            id=r["id"],
            # A résumé named after its candidate leaks identity — mask the
            # filename under blind review, keeping only its extension.
            original_filename=(
                redacted_filename(r["original_filename"])
                if blind
                else r["original_filename"]
            ),
            status=r["status"],
            uploaded_at=r["uploaded_at"],
            parsed_at=r["parsed_at"],
            candidate_name=None if blind else r["candidate_name"],
            has_cover_letter=r["has_cover_letter"],
            withdrawn_at=r["withdrawn_at"],
            withdrawal_reason=r["withdrawal_reason"],
            # ``COALESCE(... , false)`` in the SQL guarantees a real bool from
            # a live row; ``bool(...)`` also folds a ``None`` (a pre-feature
            # row / a mocked Record without the key) to ``False``.
            degraded=bool(r["degraded"]),
            # SPONSOR §O2. Falls back to "unknown" for a mocked Record without
            # the key — never to "not_eligible". Absence of a declaration is
            # not a negative declaration, and this default is the last place
            # that rule can be broken before it reaches a screen.
            work_authorization=r["work_authorization"] or "unknown",
            reparse_queued=bool(r["reparse_queued"]),
        )
        for r in rows
    ]


async def get_one(
    conn: DbConn,
    resume_id: UUID,
    *,
    reveal: bool = False,
    user_id: UUID | None = None,
) -> ResumeOut:
    """Fetch + decrypt one résumé. Opens its own transaction and sets the PII
    key. ``reveal=True`` bypasses blind-review masking (the audited un-blind
    path). Under blind review, identity is redacted BEFORE the DTO is built
    (ADR-006 §4) — no decrypted PII ever reaches ``ResumeOut``.

    FU-6 slice 6 (ADR-020 §3/§5) — ``user_id`` row-scopes the read via an
    ``EXISTS`` predicate against ``job_assignees`` (keyed on
    ``resumes.job_id``). A résumé that exists but is not assigned to
    ``user_id`` is filtered out at the SQL layer (0 rows), which this
    function surfaces as ``NotFoundError`` — observationally identical to a
    genuinely nonexistent résumé id (ADR-020 §5: 404, never 403). ``None``
    (the default, unscoped callers) leaves the SQL byte-identical to before
    this slice — no predicate, no extra bind arg.
    """
    async with conn.transaction():
        await set_pii_key(conn)
        if user_id is None:
            row = await conn.fetchrow(_GET_SQL, resume_id)
        else:
            query = f"{_GET_SQL} AND {_RESUME_ASSIGNEE_EXISTS_SQL.format(n=2)}"
            row = await conn.fetchrow(query, resume_id, user_id)
    if row is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    parsed: ResumeParsed | None = None
    raw_parsed = row["parsed"]
    if raw_parsed is not None:
        if isinstance(raw_parsed, str):
            raw_parsed = json.loads(raw_parsed)
        parsed = ResumeParsed.model_validate(raw_parsed)

    cover_parsed = _parse_cover_letter(row["cover_letter_parsed"])

    blind = (not reveal) and await conn.fetchval(_BLIND_CHECK_SQL, resume_id)
    if blind:
        location = parsed.candidate.location if parsed else None
        shown_location = None if is_foreign_location(location) else location
        return ResumeOut(
            id=row["id"],
            job_id=row["job_id"],
            # A résumé named after its candidate ("Jane_Smith_Resume.pdf")
            # leaks identity verbatim — mask it, keeping only the extension.
            original_filename=redacted_filename(row["original_filename"]),
            mime_type=row["mime_type"],
            file_size_bytes=row["file_size_bytes"],
            sha256=row["sha256"],
            candidate=CandidateInfo(
                name=None, email=None, phone=None, location=shown_location
            ),
            candidate_email_hash=row["candidate_email_hash"],
            parsed=_blind_parsed(parsed, row["c_name"], row["c_email"], row["c_phone"]),
            status=row["status"],
            uploaded_by=row["uploaded_by"],
            uploaded_at=row["uploaded_at"],
            parsed_at=row["parsed_at"],
            failure_reason=row["failure_reason"],
            consent_acknowledged=row["consent_acknowledged"],
            blinded=True,
            # The cover letter carries PII (name/address) — withhold it under
            # blind review (an audited reveal surfaces it, like the name).
            cover_letter_text=None,
            cover_letter_parsed=None,
            # ADR-026 (FU-8): withdrawal state is not PII — surfaced under blind.
            withdrawn_at=row["withdrawn_at"],
            withdrawal_reason=row["withdrawal_reason"],
            # SPONSOR §O2 -- surfaced on the BLIND path too: it is screening
            # state, not identity, and the band it drives has to be explainable.
            work_authorization=row["work_authorization"] or "unknown",
        )

    return ResumeOut(
        id=row["id"],
        job_id=row["job_id"],
        original_filename=row["original_filename"],
        mime_type=row["mime_type"],
        file_size_bytes=row["file_size_bytes"],
        sha256=row["sha256"],
        candidate=CandidateInfo(
            name=row["c_name"],
            email=row["c_email"],
            phone=row["c_phone"],
            location=parsed.candidate.location if parsed else None,
        ),
        candidate_email_hash=row["candidate_email_hash"],
        parsed=parsed,
        status=row["status"],
        uploaded_by=row["uploaded_by"],
        uploaded_at=row["uploaded_at"],
        parsed_at=row["parsed_at"],
        failure_reason=row["failure_reason"],
        consent_acknowledged=row["consent_acknowledged"],
        cover_letter_text=row["cl_text"],
        cover_letter_parsed=cover_parsed,
        withdrawn_at=row["withdrawn_at"],
        withdrawal_reason=row["withdrawal_reason"],
        work_authorization=row["work_authorization"] or "unknown",
    )


def _parse_cover_letter(raw: Any) -> CoverLetterParsed | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = json.loads(raw)
    return CoverLetterParsed.model_validate(raw)


def _blind_parsed(
    parsed: ResumeParsed | None,
    name: str | None,
    email: str | None,
    phone: str | None,
) -> ResumeParsed | None:
    """Mask the candidate for blind review: scrub name/contact from the text
    (summary, chunk text, experience bullets), replace employer + school names
    with stable labels in both the structured fields and the prose, drop
    graduation years, and mask **foreign** locations. Job titles, degree, field,
    employment dates, skills, and Canadian locations are left intact."""
    if parsed is None:
        return None

    labels = blind_label_map(
        employers=[e.company for e in parsed.experience],
        institutions=[ed.institution for ed in parsed.education],
    )
    location = parsed.candidate.location
    shown_location = None if is_foreign_location(location) else location

    def _r(text: str) -> str:
        return redact_text(
            text,
            name=name,
            email=email,
            phone=phone,
            term_map=labels,
            location=location,
            redact_locations=True,
        )

    return parsed.model_copy(
        update={
            "candidate": CandidateInfo(
                name=None, email=None, phone=None, location=shown_location
            ),
            "summary": _r(parsed.summary),
            "chunks": [
                c.model_copy(update={"text": _r(c.text)}) for c in parsed.chunks
            ],
            # Cover-letter chunk text carries the candidate's OWN letterhead
            # (name/email/phone in the first ~200 chars) — redact it exactly
            # like the résumé chunks so blind ResumeOut can't leak identity.
            "cover_letter_chunks": [
                c.model_copy(update={"text": _r(c.text)})
                for c in parsed.cover_letter_chunks
            ],
            "experience": [
                e.model_copy(
                    update={
                        "company": labels.get(e.company.strip(), e.company),
                        "bullets": [
                            b.model_copy(update={"text": _r(b.text)}) for b in e.bullets
                        ],
                    }
                )
                for e in parsed.experience
            ],
            "education": [
                ed.model_copy(
                    update={
                        "institution": labels.get(
                            ed.institution.strip(), ed.institution
                        ),
                        "year": None,  # graduation year is an age proxy
                    }
                )
                for ed in parsed.education
            ],
        }
    )


# ── withdrawal lifecycle (ADR-026, FU-8) ─────────────────────────────────────

_RESUME_EXISTS_SQL = "SELECT id FROM resumes WHERE id = $1"

# Guarded UPDATEs: the ``withdrawn_at`` predicate makes both operations
# idempotent — a second withdraw (or reinstate) matches zero rows, so no audit
# or outbox row is written.
_WITHDRAW_SQL = (
    "UPDATE resumes SET withdrawn_at = now(), withdrawal_reason = $2 "
    "WHERE id = $1 AND withdrawn_at IS NULL"
)
_REINSTATE_SQL = (
    "UPDATE resumes SET withdrawn_at = NULL, withdrawal_reason = NULL "
    "WHERE id = $1 AND withdrawn_at IS NOT NULL"
)

# SPONSOR 2026-09-02 §O2 — the work-authorization declaration.
#
# Guarded on ``work_authorization IS DISTINCT FROM $2`` so re-declaring the
# SAME state matches zero rows and writes no audit entry. ``IS DISTINCT FROM``
# rather than ``<>`` is deliberate even though the column is NOT NULL: it
# survives the column ever being made nullable, and ``<>`` would silently
# start matching zero rows for every NULL if that happened.
#
# The trail must record DECISIONS, not clicks — without the guard, a recruiter
# reopening a form manufactures audit rows for a decision nobody re-made, and
# an audit log padded with non-events is one nobody reads.
_SET_WORK_AUTHORIZATION_SQL = (
    "UPDATE resumes SET work_authorization = $2 "
    "WHERE id = $1 AND work_authorization IS DISTINCT FROM $2"
)

# Same idempotency guard, extended to the two independent internal-employee
# booleans: a re-declaration of the identical (apsa, cupe) pair matches zero
# rows and writes no audit entry.
_SET_INTERNAL_STATUS_SQL = (
    "UPDATE resumes SET internal_apsa = $2, internal_cupe = $3 "
    "WHERE id = $1 AND (internal_apsa IS DISTINCT FROM $2 "
    "OR internal_cupe IS DISTINCT FROM $3)"
)

# The last DELIVERED ``resume.parsed`` payload for this résumé — the exact
# bytes reinstate REPLAYS (never re-embeds; ADR-026 decision 1).
_LAST_PARSED_PAYLOAD_SQL = (
    "SELECT payload FROM outbox "
    "WHERE aggregate_id = $1 AND event_type = 'resume.parsed' "
    "AND delivered_at IS NOT NULL "
    # Only a payload NEWER than the aggregate's latest reset
    # (``resume.unprojected``) describes the current document. An older one is
    # the pre-regenerate / pre-Replace document and must never be re-projected.
    "AND id > COALESCE((SELECT max(id) FROM outbox "
    "WHERE aggregate_id = $1 AND event_type = 'resume.unprojected'), 0) "
    "ORDER BY delivered_at DESC, id DESC LIMIT 1"
)

# A cleanly parsed (non-degraded, non-null ``parsed``) row, read inside the
# reinstate transaction to decide whether a missing payload means "re-parse".
_REINSTATE_CLEAN_PARSED_SQL = (
    "SELECT 1 FROM resumes WHERE id = $1 AND status = 'parsed' "
    "AND parsed IS NOT NULL "
    "AND COALESCE((parsed->>'degraded')::bool, false) IS NOT TRUE"
)

# The five lifecycle buckets partition the job's résumés, PLUS a SIXTH
# ``'degraded'`` row (FU-7 §4 / ADR-030) UNIONed into the SAME result set — a
# SUB-count of ``parsed`` (degraded ⊆ parsed), never a peer bucket, so
# ``parsed`` keeps counting ALL parsed rows. The degraded row is emitted even
# at zero. A withdrawn-then-degraded row is excluded from the degraded row (it
# lands in the ``withdrawn`` peer bucket, so counting it here would break the
# ⊆-parsed invariant); a ``parsed IS NULL`` row COALESCEs to false.
_STATUS_BREAKDOWN_SQL = (
    "SELECT CASE WHEN withdrawn_at IS NOT NULL THEN 'withdrawn' "
    "ELSE status::text END AS bucket, count(*) AS n "
    "FROM resumes WHERE job_id = $1 GROUP BY 1 "
    "UNION ALL "
    "SELECT 'degraded' AS bucket, count(*) AS n FROM resumes "
    "WHERE job_id = $1 AND withdrawn_at IS NULL AND status = 'parsed' "
    "AND COALESCE((parsed->>'degraded')::bool, false) IS TRUE"
)


async def withdraw_resume(
    conn: DbConn,
    resume_id: UUID,
    *,
    reason: str | None,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> bool:
    """Exclude a résumé from ranking without deleting it (ADR-026 decision 2).

    Idempotent: the guarded UPDATE (``WHERE withdrawn_at IS NULL``) applies to
    at most one row. When it applies, an ``audit_log`` row and a
    ``resume.withdrawn`` outbox event (the un-project signal) are written in
    the SAME transaction (atomic). An already-withdrawn résumé matches zero
    rows and is a quiet no-op success — no new audit/outbox row, no error.

    Raises ``NotFoundError`` for a résumé id that does not exist at all.
    Returns whether the withdrawal actually applied.
    """
    exists = await conn.fetchval(_RESUME_EXISTS_SQL, resume_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    async with conn.transaction():
        result = await conn.execute(_WITHDRAW_SQL, resume_id, reason)
        if not result.endswith(" 1"):
            return False
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="withdraw_resume",
            subject_type="resume",
            subject_id=resume_id,
            details={"reason": reason} if reason else None,
        )
        await outbox_service.enqueue_outbox(
            conn,
            aggregate="resume",
            aggregate_id=resume_id,
            event_type="resume.withdrawn",
            payload={},
        )
    return True


async def reinstate_resume(
    conn: DbConn,
    resume_id: UUID,
    *,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
    enqueue_parse: Callable[[UUID], Awaitable[None]] | None = None,
) -> bool:
    """Re-enter a withdrawn résumé into the ranking pool (ADR-026 decision 1).

    REPLAYS the last delivered ``resume.parsed`` payload that is NEWER than the
    aggregate's latest ``resume.unprojected`` — it never re-embeds (no
    ``llm``/``embedder`` parameter, mirroring ``project_resume``'s ADR-008
    guarantee). An older payload describes the document a Regenerate or Replace
    has since superseded, and replaying it would project the OLD skills while
    Postgres holds the new document.

    When nothing qualifies:

    * a cleanly parsed, non-degraded row would silently fall out of ranking
      (its parse ran while it was withdrawn, so projection was skipped). It is
      reset for a re-parse in the same transaction (reset, audit,
      ``resume.unprojected``) and, once that has committed, ``enqueue_parse``
      is awaited so the fresh parse projects normally. Without a callback the
      row is simply left ``uploaded``; the stalled-parse reconciler queues it
      after its grace period;
    * a degraded or failed row stays out of ranking, which is correct;
    * a row withdrawn before it was ever parsed (``uploaded``/``parsing``)
      re-enters through its own queued parse.

    Idempotent via the guarded UPDATE (``WHERE withdrawn_at IS NOT NULL``): a
    non-withdrawn résumé is a quiet no-op. Raises ``NotFoundError`` for a
    résumé id that does not exist at all. Returns whether the reinstatement
    actually applied.
    """
    exists = await conn.fetchval(_RESUME_EXISTS_SQL, resume_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    needs_parse = False
    async with conn.transaction():
        result = await conn.execute(_REINSTATE_SQL, resume_id)
        if not result.endswith(" 1"):
            return False
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="reinstate_resume",
            subject_type="resume",
            subject_id=resume_id,
        )
        raw_payload = await conn.fetchval(_LAST_PARSED_PAYLOAD_SQL, resume_id)
        if raw_payload is not None:
            payload = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
            await outbox_service.enqueue_outbox(
                conn,
                aggregate="resume",
                aggregate_id=resume_id,
                event_type="resume.parsed",
                payload=payload,
            )
        elif await conn.fetchval(_REINSTATE_CLEAN_PARSED_SQL, resume_id) is not None:
            needs_parse = await reset_for_reparse(
                conn,
                resume_id,
                actor_kind=actor_kind,
                actor_user_id=actor_user_id,
                actor_service=actor_service,
            )
    if needs_parse and enqueue_parse is not None:
        try:
            await enqueue_parse(resume_id)
        except Exception:  # noqa: BLE001 - the reinstate has committed
            logger.warning(
                "reinstate: could not enqueue the re-parse for %s; the stalled-parse "
                "reconciler will pick the row up",
                resume_id,
                exc_info=True,
            )
    return True


DocumentKind = Literal["resume", "cover_letter"]

#: Served when a blob key's extension is not one we recognise. NEVER guess
#: ``application/pdf``: a browser told a DOCX is a PDF renders garbage, and the
#: recruiter's conclusion is that the product corrupted the file.
_FALLBACK_MEDIA_TYPE = "application/octet-stream"

_DOCUMENT_SQL = (
    "SELECT blob_key, mime_type, original_filename, cover_letter_blob_key "
    "FROM resumes WHERE id = $1"
)


@dataclass(frozen=True)
class DocumentDownload:
    """One candidate document, ready to stream back."""

    filename: str
    media_type: str
    data: bytes


async def read_document(
    conn: DbConn,
    blob_store: BlobStore,
    resume_id: UUID,
    *,
    kind: DocumentKind,
    user_id: UUID | None,
    actor_kind: str = "service",
    actor_user_id: UUID | None = None,
    actor_service: str | None = None,
) -> DocumentDownload:
    """Read one candidate document out of the blob store, audited.

    SPONSOR 2026-09-02 §O4 — the first route in this product that returns a
    raw candidate document, and therefore the first new PII-egress surface
    since the pilot went live.

    **The ordering is reveal's ordering** (ADR-016 §7, ADR-020 §5): the
    scoped existence probe runs FIRST, so a caller denied by row scoping gets
    a 404 indistinguishable from a genuinely missing résumé, leaves no audit
    row, and causes no blob read. Only then is the download audited, and only
    then is the blob touched.

    **Every download is audited, blind job or not.** One rule, deliberately
    without a branch. A blind job's document discloses identity outright (the
    name is inside the file), so a download there is a reveal by another
    route and owes the same evidence; a non-blind job's document is still a
    candidate record leaving the system. Putting the branch in would place it
    exactly where a later edit is most likely to invert it.

    ``NotFoundError`` covers three cases on purpose — no such résumé, not
    yours, and no document of that kind — because distinguishing them for the
    caller would leak which of the three it was.
    """
    row = (
        await conn.fetchrow(
            f"{_DOCUMENT_SQL} AND {_RESUME_ASSIGNEE_EXISTS_SQL.format(n=2)}",
            resume_id,
            user_id,
        )
        if user_id is not None
        else await conn.fetchrow(_DOCUMENT_SQL, resume_id)
    )
    if row is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    if kind == "resume":
        key = row["blob_key"]
        # The résumé's own type is stored; the cover letter's is not.
        media_type = row["mime_type"] or _media_type_for_key(key)
    else:
        key = row["cover_letter_blob_key"]
        # There is no ``cover_letter_mime_type`` column. The extension on the
        # server-generated ``cover_letters/{uuid}.{ext}`` key is the only
        # record of the type.
        media_type = _media_type_for_key(key) if key else _FALLBACK_MEDIA_TYPE
    if not key:
        # Most résumés have no cover letter. A 200 with an empty body would
        # hand the recruiter a zero-byte file and no explanation.
        raise NotFoundError(
            f"resume {resume_id} has no {kind}", resume_id=str(resume_id)
        )

    await audit_service.record_audit(
        conn,
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        actor_service=actor_service,
        action="download_document",
        subject_type="resume",
        subject_id=resume_id,
        details={"kind": kind},
    )

    data = await blob_store.get(key)
    return DocumentDownload(
        # DERIVED from the résumé id, never ``original_filename``. That field
        # is candidate-supplied and routinely "Jane_Smith_Resume.pdf". The
        # document's CONTENT discloses identity and the audit row is what
        # justifies that — but a filename is a different surface: it lands in
        # a downloads folder, a shared drive, an email attachment and a
        # screenshot, all detached from the audit row. The extension is kept
        # so the file still opens.
        filename=f"{kind}-{resume_id}{_suffix_for_key(key)}",
        media_type=media_type,
        data=data,
    )


def _suffix_for_key(key: str) -> str:
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    return f".{ext}" if ext else ""


def _media_type_for_key(key: str) -> str:
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    return _EXT_MIME.get(ext, _FALLBACK_MEDIA_TYPE)


async def set_work_authorization(
    conn: DbConn,
    resume_id: UUID,
    *,
    status: WorkAuthorization,
    note: str | None,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> bool:
    """Record the candidate's Canadian work-authorization declaration.

    SPONSOR 2026-09-02 §O2. A recruiter DECLARING what the candidate stated —
    the system never infers this. There is deliberately no LLM path here: the
    signal is absent from most résumés, and a guess on a ground adjacent to
    national origin and immigration status is a fabricated adverse finding.

    Shaped exactly like ``withdraw_resume`` (ADR-026) because it is the same
    kind of act: an audited, reversible, human decision with a consequence for
    a real person.

    * **Idempotent.** The guarded UPDATE applies to at most one row;
      re-declaring the same state is a quiet no-op success — no second audit
      row, no error.
    * **Audited on every APPLIED change, including the correction back to
      ``unknown``.** Undoing an adverse decision is exactly as much a decision
      as making one; a trail that records only the accusation is not a trail.
    * **No outbox event.** Unlike a withdrawal, this changes nothing the graph
      knows about — eligibility is a screening attribute, not a ranking input,
      and the band is applied at read time. Enqueuing here would trigger a
      pointless re-projection AND imply to a future reader that eligibility
      feeds the graph. It must not.

    Raises ``NotFoundError`` for a résumé id that does not exist at all.
    Returns whether the declaration actually changed anything.
    """
    exists = await conn.fetchval(_RESUME_EXISTS_SQL, resume_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    async with conn.transaction():
        result = await conn.execute(_SET_WORK_AUTHORIZATION_SQL, resume_id, status)
        if not result.endswith(" 1"):
            return False
        # ``status`` is always recorded; ``note`` only when the recruiter gave
        # one. The status is the decision and must never be absent from the
        # trail, which is why it is not folded into the same optional dict the
        # withdrawal reason uses.
        details: dict[str, Any] = {"status": status}
        if note:
            details["note"] = note
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="set_work_authorization",
            subject_type="resume",
            subject_id=resume_id,
            details=details,
        )
    return True


async def set_internal_status(
    conn: DbConn,
    resume_id: UUID,
    *,
    internal_apsa: bool,
    internal_cupe: bool,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> bool:
    """Record whether the candidate is an existing SFU employee under the
    APSA or CUPE bargaining unit.

    Sponsor Requirements PR2 slice 2. Shaped exactly like
    ``set_work_authorization`` because it is the same kind of act: an
    audited, reversible, human (or roster-reconciliation) declaration about a
    real person. This is the ONLY place ``internal_apsa``/``internal_cupe``
    are ever written — ``candidate_roster_service.reconcile_candidate_roster``
    calls it, never the columns directly.

    * **Idempotent.** The guarded UPDATE applies to at most one row;
      re-declaring the same ``(internal_apsa, internal_cupe)`` pair is a
      quiet no-op success — no second audit row, no error.
    * **Audited on every APPLIED change, including a correction back to
      ``False, False``.** Undoing a previously-declared internal-employee
      status is exactly as much a decision as making one.
    * **No outbox event.** This column IS read at rank/list time, but only as
      a plain Postgres column on the shortlist band — never via Neo4j's
      projected skill graph — so there is nothing for an outbox event to
      trigger re-projection of. Enqueuing here would be pure worker fan-out
      and would misleadingly suggest this field feeds the graph.

    Raises ``NotFoundError`` for a résumé id that does not exist at all.
    Returns whether the declaration actually changed anything.
    """
    exists = await conn.fetchval(_RESUME_EXISTS_SQL, resume_id)
    if exists is None:
        raise NotFoundError(f"resume {resume_id} not found", resume_id=str(resume_id))

    async with conn.transaction():
        result = await conn.execute(
            _SET_INTERNAL_STATUS_SQL, resume_id, internal_apsa, internal_cupe
        )
        if not result.endswith(" 1"):
            return False
        await audit_service.record_audit(
            conn,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            actor_service=actor_service,
            action="set_internal_status",
            subject_type="resume",
            subject_id=resume_id,
            details={"internal_apsa": internal_apsa, "internal_cupe": internal_cupe},
        )
    return True


async def status_breakdown(conn: DbConn, job_id: UUID) -> ResumeStatusBreakdown:
    """Per-job résumé status counts (ADR-026 decision 5).

    Five mutually-exclusive buckets: a withdrawn résumé counts as ``withdrawn``
    regardless of its parse ``status`` (the CASE puts it in that bucket), so
    the five counts partition the job's résumés. Absent buckets zero-fill, so
    a job with no résumés still yields the full five-bucket shape.

    FU-7 §4 / ADR-030: ``degraded`` is a SUB-count of ``parsed`` (degraded ⊆
    parsed), carried as a SIXTH ``'degraded'`` bucket row UNIONed into the same
    query so ``parsed`` keeps counting ALL parsed rows. A parsed résumé whose
    skills extraction fell back to the keyword scan is counted in BOTH
    ``parsed`` and ``degraded``.
    """
    rows = await conn.fetch(_STATUS_BREAKDOWN_SQL, job_id)
    counts: dict[str, int] = {
        "uploaded": 0,
        "parsing": 0,
        "parsed": 0,
        "failed": 0,
        "withdrawn": 0,
        # FU-7 §4 / ADR-030: SUB-count of parsed, carried as a 6th bucket row
        # in the same query — parsed above stays the FULL parsed count.
        "degraded": 0,
    }
    for row in rows:
        bucket = row["bucket"]
        if bucket in counts:
            counts[bucket] = row["n"]
    return ResumeStatusBreakdown(**counts)


# ── replace a résumé's file (S5) ────────────────────────────────────────────

_REPLACE_LOCK_SQL = """
SELECT id, job_id, status, withdrawn_at, blob_key, mime_type, file_size_bytes,
       sha256, cover_letter_blob_key
FROM resumes WHERE id = $1 FOR UPDATE
"""

_REPLACE_DEDUP_SQL = (
    "SELECT id FROM resumes WHERE job_id = $1 AND sha256 = $2 AND id <> $3"
)

# ``upload_resumes`` points EVERY row of a batch at one singular cover blob, so
# the old cover key may still be in use by a sibling row.
_REPLACE_COVER_SHARED_SQL = (
    "SELECT 1 FROM resumes WHERE cover_letter_blob_key = $1 AND id <> $2 LIMIT 1"
)

_REPLACE_UPDATE_SQL = """
UPDATE resumes SET
    blob_key = $2,
    original_filename = $3,
    mime_type = $4,
    file_size_bytes = $5,
    sha256 = $6,
    status = 'uploaded',
    failure_reason = NULL,
    parsed = NULL,
    parsed_at = NULL,
    reconcile_attempts = 0,
    reparse_requested_at = now(),
    cover_letter_blob_key =
        CASE WHEN $7::boolean THEN $8 ELSE cover_letter_blob_key END,
    cover_letter_text = CASE WHEN $7::boolean THEN $9 ELSE cover_letter_text END
WHERE id = $1
"""


async def _best_effort_delete(blob_store: BlobStore, key: str | None) -> None:
    if key is None:
        return
    try:
        await blob_store.delete(key)
    except Exception:  # noqa: BLE001 - best effort; orphans are the doctor's job
        logger.warning("could not delete blob %r", key, exc_info=True)


async def replace_resume_file(
    conn: DbConn,
    blob_store: BlobStore,
    resume_id: UUID,
    *,
    file: tuple[str, bytes],
    consent_acknowledged: bool,
    cover_letter_file: tuple[str, bytes] | None = None,
    cover_letter_text: str | None = None,
    actor_kind: str,
    actor_user_id: UUID | None,
    actor_service: str | None,
) -> None:
    """Swap a résumé's file for a new one and queue a re-parse, keeping the row.

    Order: validate (no I/O) -> put the NEW blob under a fresh key -> one
    transaction (lock, refuse withdrawn / in-flight / same-file / duplicate,
    UPDATE, audit, outbox) -> commit -> best-effort delete of the OLD blob(s).
    Any failure after the put deletes only the NEW blob(s) and re-raises. The
    audit row carries hashes and sizes only, never a filename (it is often the
    candidate's name). ``consent_acknowledged``/``uploaded_by``/``uploaded_at``
    are not touched. The caller enqueues ``parse_resume`` after this returns.
    """
    if not consent_acknowledged:
        raise ValueError("consent_acknowledged must be true before replacing a file")
    if cover_letter_file is not None and cover_letter_text is not None:
        raise ValueError("give a cover letter file or cover letter text, not both")
    name, data = file
    if len(data) == 0:
        raise ValueError("file is empty")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise FileRejectedError(
            f"file is {len(data)} bytes; the cap is {_MAX_UPLOAD_BYTES}"
        )
    if name.lower().endswith(".zip"):
        raise ValueError("a zip archive cannot replace a single résumé")
    try:
        mime = detect_mime(name, data)
    except UnsupportedMimeError as exc:
        raise ValueError(str(exc)) from exc
    if name.lower().endswith(".pdf"):
        combined = await asyncio.to_thread(
            combined_export.looks_like_combined_export, data, "application/pdf"
        )
        if combined is not None:
            raise ValueError(f"combined export refused: {combined}")
    cover_payload: tuple[str, bytes, str] | None = None
    if cover_letter_file is not None:
        cover_payload = _validate_cover_letter_file(cover_letter_file)

    sha = hashlib.sha256(data).hexdigest()
    new_key = f"resumes/{resume_id}-{uuid4()}.{_MIME_EXT[mime]}"
    new_cover_key = cover_payload[0] if cover_payload is not None else None
    cover_replaced = cover_payload is not None or cover_letter_text is not None

    put_keys: list[str] = []
    old_cover_shared = False
    try:
        await blob_store.put(new_key, data, content_type=mime)
        put_keys.append(new_key)
        if cover_payload is not None:
            await blob_store.put(
                cover_payload[0], cover_payload[1], content_type=cover_payload[2]
            )
            put_keys.append(cover_payload[0])

        async with conn.transaction():
            row = await conn.fetchrow(_REPLACE_LOCK_SQL, resume_id)
            if row is None:
                raise NotFoundError(
                    f"resume {resume_id} not found", resume_id=str(resume_id)
                )
            if row["withdrawn_at"] is not None:
                raise ConflictError(
                    "this résumé is withdrawn; reinstate it before replacing its file"
                )
            if row["status"] in ("uploaded", "parsing"):
                raise ConflictError(
                    "this résumé is already queued or running; "
                    "wait for it to finish before replacing its file"
                )
            if row["sha256"] == sha:
                raise ConflictError(
                    "this is the same file the résumé already has; use Re-parse"
                )
            if await conn.fetchval(_REPLACE_DEDUP_SQL, row["job_id"], sha, resume_id):
                raise ConflictError(
                    "this file was already uploaded for this job as another résumé"
                )
            if cover_replaced and row["cover_letter_blob_key"] is not None:
                old_cover_shared = (
                    await conn.fetchval(
                        _REPLACE_COVER_SHARED_SQL,
                        row["cover_letter_blob_key"],
                        resume_id,
                    )
                    is not None
                )
            encrypted_cover: bytes | None = None
            if cover_letter_text is not None:
                await pii_service.set_pii_key(conn)
                encrypted_cover = await pii_service.encrypt(conn, cover_letter_text)
            try:
                await conn.execute(
                    _REPLACE_UPDATE_SQL,
                    resume_id,
                    new_key,
                    name,
                    mime,
                    len(data),
                    sha,
                    cover_replaced,
                    new_cover_key,
                    encrypted_cover,
                )
            except asyncpg.UniqueViolationError as exc:
                raise ConflictError(
                    "this file was already uploaded for this job as another résumé"
                ) from exc
            await audit_service.record_audit(
                conn,
                actor_kind=actor_kind,
                actor_user_id=actor_user_id,
                actor_service=actor_service,
                action="replace_resume",
                subject_type="resume",
                subject_id=resume_id,
                details={
                    "old_sha256": row["sha256"],
                    "new_sha256": sha,
                    "old_size": row["file_size_bytes"],
                    "new_size": len(data),
                    "new_mime": mime,
                    "cover_replaced": cover_replaced,
                },
            )
            await outbox_service.enqueue_outbox(
                conn,
                aggregate="resume",
                aggregate_id=resume_id,
                event_type="resume.unprojected",
                payload={},
            )
    except BaseException:
        for key in put_keys:
            await _best_effort_delete(blob_store, key)
        raise

    await _best_effort_delete(blob_store, row["blob_key"])
    # A cover blob a sibling row of the same upload batch still references must
    # survive (security review F1); only the last reference deletes it.
    if cover_replaced and not old_cover_shared:
        await _best_effort_delete(blob_store, row["cover_letter_blob_key"])
