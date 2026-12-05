"""
Ron's review of CV (7), 2026-12-04:
- "Completed" under a degree says nothing: nobody lists a degree they did not
  finish. A bare completion status is dropped everywhere (writer, PDF, DOCX).
- Five bullets left one word alone on their last line ("churn."). The PDF
  now pulls it back (a small spacing change) or balances the last line.
"""
import asyncio
import io
import re

import pytest

from backend.models.cv import education_note


@pytest.mark.parametrize("raw", ["Completed", "completed.", " Graduated ", "Finished", "הושלם", "סיים", "בוגר"])
def test_a_bare_completion_status_is_dropped(raw):
    assert education_note(raw) == ""


@pytest.mark.parametrize("raw", ["Graduated with Distinction", "Dean's List", "GPA: 92", "Expected 2026", "In progress"])
def test_a_real_note_is_kept(raw):
    assert education_note(raw) == raw


_CV = {
    "header": {"target_title": "Account Manager | Global Business Solutions"},
    "summary": "Account management specialist with 300+ client accounts.",
    "experience": [{"role": "Team Manager - Partnerships & Customer Service", "company": "GO-OUT",
                    "dates": "2025 - 2026", "bullets": [
        "Re-engaged at-risk client accounts, negotiating exclusivity agreements with 30+ organizers to prevent churn.",
        "Upsold paid social media promotion services to existing accounts, generating new recurring revenue streams.",
        "Built Monday.com workflows replacing unstructured chats, saving 3+ hours weekly and improving team tracking.",
        "Managed portfolio of 300+ active client accounts, delivering onboarding, platform training, and ongoing support.",
    ]}],
    "education": [{"degree": "B.A. Business Administration & Digital Innovation", "institution": "Reichman University",
                   "dates": "2020 - 2023", "honors": "Completed"}],
    "languages": [{"language": "Hebrew", "level": "Native"}],
}
_CONTACT = {"name": "Test Candidate", "email": "t@example.com", "phone": "050", "linkedin": "", "location": "Tel Aviv"}


def _pdf_text(template_id, monkeypatch):
    pymupdf = pytest.importorskip("pymupdf")
    from backend.services import pdf_builder as pb
    monkeypatch.setattr(pb, "_load_contact", lambda u: dict(_CONTACT))
    pdf = asyncio.run(pb.build_pdf(_CV, template_id=template_id, user_id="u"))
    return pymupdf.open(stream=pdf)[0].get_text()


@pytest.mark.parametrize("template_id", ["ats_clean", "midnight"])
def test_no_bullet_leaves_one_word_alone_and_no_completed(template_id, monkeypatch):
    text = _pdf_text(template_id, monkeypatch)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    assert len(lines) > 10, "the PDF was rendered and read"
    lone = [l for l in lines if len(l.split()) == 1 and l.endswith(".") and l != "B.A."]
    assert lone == []
    assert "Completed" not in text
    # Every bullet word still reaches the text layer separately.
    for b in _CV["experience"][0]["bullets"]:
        for w in re.findall(r"[A-Za-z]{4,}", b):
            assert w in text


def test_the_word_file_has_no_completed():
    docx = pytest.importorskip("docx")
    from backend.services.docx_builder import build_docx
    d = docx.Document(io.BytesIO(build_docx(_CV, user_id="u", contact=_CONTACT)))
    texts = [p.text for p in d.paragraphs]
    assert any("Reichman University" in t for t in texts)
    assert not any("Completed" in t for t in texts)
