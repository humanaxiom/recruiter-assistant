"""RED -- the surname ALONE never vouches for an anonymized copy.

Incident (2026-12-02): on the stress stack the parser stored invented names such
as "Candidate 4821 Synthetic". Two real resumes held the ordinary word
"synthetic" ("synthetic data pipelines"), the surname-alone vouch passed, the
fake terms were blanked, and the copy shipped as ANONYMIZED with the real name
intact.

The vouch (``_require_name_found``) now passes only when ONE of:

1. the full stored name occurs (unchanged);
2. the surname occurs ADJACENT to the given name or the given name's initial,
   in either order ("Jane Doe", "J. Doe", "Doe, Jane", "DOE, J.", "Doe J");
3. the given name AND the surname both occur as whole words anywhere.

A mononym still vouches on its one token. Synthetic names only.
"""

from __future__ import annotations

import io
import re
import zipfile
from typing import Any

import fitz  # type: ignore[import-untyped]
import pytest

INCIDENT_NAME = "Candidate 4821 Synthetic"
INCIDENT_LINES = [
    "Alex Rivera",
    "alex.rivera@example.invalid",
    "Built synthetic data pipelines.",
    "Experienced in recruiting and operations.",
]


def _terms(name: str) -> list[str]:
    from src.services.resume_export_service import collect_terms

    terms = collect_terms(name, None)
    assert terms is not None
    return terms


def _pdf(lines: list[str]) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    for i, line in enumerate(lines):
        page.insert_text((72, 72 + i * 16), line, fontsize=11)
    data: bytes = doc.tobytes()
    doc.close()
    return data


def _pdf_text(pdf: bytes) -> str:
    doc = fitz.open(stream=pdf, filetype="pdf")
    try:
        return " ".join(str(p.get_text()) for p in doc)
    finally:
        doc.close()


# ------------------------------------------------------- must be refused today


def test_the_incident_is_refused_at_text_level() -> None:
    from src.services.resume_export_service import NotAnonymizedError, redact_text

    with pytest.raises(NotAnonymizedError):
        redact_text("\n".join(INCIDENT_LINES), _terms(INCIDENT_NAME))


def test_the_incident_is_refused_at_pdf_level() -> None:
    from src.services.resume_export_service import NotAnonymizedError, redact_pdf

    with pytest.raises(NotAnonymizedError):
        redact_pdf(_pdf(INCIDENT_LINES), _terms(INCIDENT_NAME))


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Jane Baker", "Head baker at a bakery\nBuilt SQL reports"),
        ("Jane Rose", "Rose garden maintenance\nBuilt SQL reports"),
        ("Jane Young", "Mentored young adults\nBuilt SQL reports"),
        ("Jane Hunter", "Hunter College tutor\nBuilt SQL reports"),
    ],
)
def test_a_surname_that_is_an_ordinary_word_does_not_vouch(
    name: str, text: str
) -> None:
    from src.services.resume_export_service import NotAnonymizedError, redact_text

    with pytest.raises(NotAnonymizedError):
        redact_text(text, _terms(name))


@pytest.mark.parametrize(
    "line",
    ["Reference: M. Doe", "Reference: Doe, M.", "Reference: M Doe", "Mark Doe"],
)
def test_the_surname_beside_a_different_given_name_does_not_vouch(line: str) -> None:
    from src.services.resume_export_service import NotAnonymizedError, redact_text

    with pytest.raises(NotAnonymizedError):
        redact_text(f"{line}\nBuilt SQL reports", _terms("Jane Doe"))


def test_build_export_counts_a_surname_only_applicant_as_not_anonymized() -> None:
    from src.services.resume_export_service import ExportApplicant, build_export

    applicant = ExportApplicant(
        resume_pdf=_pdf(INCIDENT_LINES),
        cover_pdf=None,
        terms=_terms(INCIDENT_NAME),
    )

    result = build_export([applicant], blind_review=False)

    assert result.applicants == 1
    assert result.anonymized == 0
    assert result.not_anonymized == 1
    with zipfile.ZipFile(io.BytesIO(result.data)) as zf:
        names = zf.namelist()
    assert not [n for n in names if n.startswith("anonymized/")]


def test_build_export_still_anonymizes_a_properly_vouched_applicant() -> None:
    from src.services.resume_export_service import ExportApplicant, build_export

    applicant = ExportApplicant(
        resume_pdf=_pdf(["J. Doe", "Experienced in recruiting."]),
        cover_pdf=None,
        terms=_terms("Jane Doe"),
    )

    result = build_export([applicant], blind_review=False)

    assert result.anonymized == 1
    assert result.not_anonymized == 0
    with zipfile.ZipFile(io.BytesIO(result.data)) as zf:
        assert "anonymized/applicant-001_resume.pdf" in zf.namelist()
        body = zf.read("anonymized/applicant-001_resume.pdf")
    assert "doe" not in _pdf_text(body).casefold()


# ------------------------------------------- must pass today and after (pins)

RULE_2 = [
    "Jane Doe",
    "J. Doe",
    "J Doe",
    "Doe, Jane",
    "Doe, J.",
    "DOE, J.",
    "Doe J",
    "JANE DOE",
]


@pytest.mark.parametrize("line", RULE_2)
def test_the_surname_beside_the_given_name_or_its_initial_vouches(line: str) -> None:
    from src.services.resume_export_service import redact_text

    out = redact_text(f"Reference: {line}\nBuilt SQL reports", _terms("Jane Doe"))

    assert not re.search(r"(?i)\bdoe\b", out)
    assert out.split("\n")[-1] == "Built SQL reports"


@pytest.mark.parametrize("line", ["J. Doe", "Doe, J."])
def test_an_initial_vouches_at_pdf_level(line: str) -> None:
    from src.services.resume_export_service import redact_pdf

    out = redact_pdf(_pdf([line, "Experienced in recruiting."]), _terms("Jane Doe"))

    assert "doe" not in _pdf_text(out).casefold()
    assert "recruiting" in _pdf_text(out)


@pytest.mark.parametrize(
    "text",
    [
        "Jane A. Doe\nBuilt SQL reports",
        "Jane Q Public Doe\nBuilt SQL reports",
        "Jane\nAnalyst with SQL skills\nRegards,\nDoe",
        "Resume of Jane\nBuilt SQL reports\nSigned: Doe",
    ],
)
def test_the_given_name_and_the_surname_both_present_vouch(text: str) -> None:
    from src.services.resume_export_service import redact_text

    out = redact_text(text, _terms("Jane Doe"))

    assert not re.search(r"(?i)\bdoe\b", out)


def test_a_mononym_vouches_on_its_one_token() -> None:
    from src.services.resume_export_service import redact_text

    out = redact_text("Madonna\nBuilt SQL reports", _terms("Madonna"))

    assert not re.search(r"(?i)\bmadonna\b", out)
    assert out.split("\n")[-1] == "Built SQL reports"


def test_a_stored_name_with_a_middle_token_vouches_on_first_and_last() -> None:
    from src.services.resume_export_service import redact_text

    out = redact_text("Candidate Synthetic\nBuilt SQL reports", _terms(INCIDENT_NAME))

    assert not re.search(r"(?i)\bsynthetic\b", out)


def test_the_full_stored_name_still_vouches_as_before() -> None:
    from src.services.resume_export_service import redact_pdf

    out: Any = redact_pdf(
        _pdf(["Jane Doe", "Experienced in recruiting."]), _terms("Jane Doe")
    )

    assert "doe" not in _pdf_text(out).casefold()
