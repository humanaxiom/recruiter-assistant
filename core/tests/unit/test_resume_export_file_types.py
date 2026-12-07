"""RED -- an exported file keeps the type it was stored as.

The app accepts résumés as .pdf, .docx, .rtf and .txt
(``src.services.zip_upload._ALLOWED_EXTENSIONS``), but ``build_export`` named
every file ``_resume.pdf`` / ``_cover_letter.pdf``. On the stress stack
(2026-12-07) a plain-text résumé shipped as ``applicant-001_resume.pdf`` and
the product owner could not open it.

Contract pinned for ``src.services.resume_export_service.build_export``:

* an as-is entry's extension follows the stored bytes: ``%PDF`` -> ``.pdf``,
  a ZIP container (``PK\\x03\\x04``) -> ``.docx``, ``{\\rtf`` -> ``.rtf``, and
  anything else -> ``.txt``; the bytes are written unchanged;
* a non-PDF file is never anonymized (no ``anonymized/`` entry), and the
  applicant still counts as not anonymized;
* a PDF keeps the ``.pdf`` names it had.
"""

from __future__ import annotations

import io
import zipfile
from typing import Any

import fitz  # type: ignore[import-untyped]
import pytest

NAME = "Testy McTestface"
TERMS = [NAME, "Testy", "McTestface"]

TXT = b"Testy McTestface\nExperienced in recruiting.\n"
RTF = b"{\\rtf1\\ansi Testy McTestface\\par}"
DOCX = b"PK\x03\x04" + b"\x00" * 60


def _pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), NAME, fontsize=11)
    page.insert_text((72, 90), "Experienced in recruiting.", fontsize=11)
    data: bytes = doc.tobytes()
    doc.close()
    return data


def _build(applicants: list[Any]) -> tuple[zipfile.ZipFile, Any]:
    from src.services.resume_export_service import build_export

    result = build_export(applicants, blind_review=False)
    return zipfile.ZipFile(io.BytesIO(result.data)), result


def _applicant(resume: bytes, cover: bytes | None = None) -> Any:
    from src.services.resume_export_service import ExportApplicant

    return ExportApplicant(resume_pdf=resume, cover_pdf=cover, terms=TERMS)


@pytest.mark.parametrize(
    ("data", "ext"), [(TXT, "txt"), (RTF, "rtf"), (DOCX, "docx")]
)
def test_a_non_pdf_resume_keeps_its_own_extension(data: bytes, ext: str) -> None:
    zf, _ = _build([_applicant(data)])
    names = zf.namelist()
    assert f"as-is/applicant-001_resume.{ext}" in names
    assert "as-is/applicant-001_resume.pdf" not in names
    assert zf.read(f"as-is/applicant-001_resume.{ext}") == data


def test_a_non_pdf_cover_letter_keeps_its_own_extension() -> None:
    zf, _ = _build([_applicant(_pdf(), cover=TXT)])
    names = zf.namelist()
    assert "as-is/applicant-001_cover_letter.txt" in names
    assert "as-is/applicant-001_cover_letter.pdf" not in names


def test_a_non_pdf_is_never_in_the_anonymized_folder() -> None:
    zf, result = _build([_applicant(TXT)])
    assert not [n for n in zf.namelist() if n.startswith("anonymized/")]
    assert result.anonymized == 0
    assert result.not_anonymized == 1


def test_a_pdf_keeps_its_pdf_names() -> None:
    zf, result = _build([_applicant(_pdf())])
    names = zf.namelist()
    assert "as-is/applicant-001_resume.pdf" in names
    assert "anonymized/applicant-001_resume.pdf" in names
    assert result.anonymized == 1
