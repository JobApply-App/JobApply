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


# ── The Word file fits one page (Ron's DOCX, 2026-12-05) ─────────────────────

def _long_cv():
    bullet = ("Re-engaged hundreds of at-risk accounts, negotiating exclusivity agreements "
              "with 30+ enterprise clients across the region.")
    return {
        "header": {"target_title": "Customer Success Manager | Financial Services"},
        "summary": "Customer success and account management lead. " * 6,
        "experience": [{"role": f"Role {i}", "company": f"Company {i}", "dates": "2020 - 2023",
                        "bullets": [bullet] * 4} for i in range(5)],
        "military_service": {"role_title": "Bureau Clerk", "unit_type": "IDF", "dates": "2018 - 2020",
                             "key_responsibilities": [bullet, bullet]},
        "education": [{"degree": "B.A. Business Administration", "institution": "Reichman University",
                       "dates": "2020 - 2023"}],
        "skills": {"categories": [{"label": "Skills", "items": ["Account Retention", "Onboarding"]}]},
        "languages": [{"language": "Hebrew", "level": "Native"}],
    }


def test_a_long_word_file_is_fitted_to_one_page_within_the_rulebook():
    docx = pytest.importorskip("docx")
    pytest.importorskip("pymupdf")
    from backend.services.docx_builder import build_docx, _height
    d = docx.Document(io.BytesIO(build_docx(_long_cv(), user_id="u", contact=_CONTACT)))
    needed, page = _height(d)
    sec = d.sections[0]
    assert needed <= page, f"{needed:.0f} of {page:.0f}pt"
    assert sec.left_margin.cm >= 1.27 - 0.01 and d.styles["Normal"].font.size.pt >= 10
    bullets = [p.text for p in d.paragraphs if p.style.name == "List Bullet"]
    assert 5 <= len(bullets) < 22, "bullets were cut from the oldest roles, one a role kept"


def test_a_short_word_file_keeps_the_roomy_layout():
    docx = pytest.importorskip("docx")
    pytest.importorskip("pymupdf")
    from backend.services.docx_builder import build_docx
    d = docx.Document(io.BytesIO(build_docx(_CV, user_id="u", contact=_CONTACT)))
    assert round(d.sections[0].left_margin.cm, 1) == 2.0
    assert d.styles["Normal"].font.size.pt == 10.5


def test_line_spacing_is_set_not_inherited():
    """The template's defaults add 1.15 spacing; the measurement assumed none
    and called a ~113% page 98%."""
    docx = pytest.importorskip("docx")
    from backend.services.docx_builder import build_docx
    d = docx.Document(io.BytesIO(build_docx(_CV, user_id="u", contact=_CONTACT)))
    assert d.styles["Normal"].paragraph_format.line_spacing in (1.15, 1.0)


def test_word_does_not_open_it_in_compatibility_mode():
    """Mode 14 (the template's) makes Word show "Compatibility Mode"."""
    docx = pytest.importorskip("docx")
    from docx.oxml.ns import qn
    from backend.services.docx_builder import build_docx
    d = docx.Document(io.BytesIO(build_docx(_CV, user_id="u", contact=_CONTACT)))
    modes = [c.get(qn("w:val")) for c in d.settings.element.iter(qn("w:compatSetting"))
             if c.get(qn("w:name")) == "compatibilityMode"]
    assert modes == ["15"]


# ── Company names keep the profile's spelling (2026-12-05) ───────────────────

def test_a_company_gets_the_profiles_spelling_back(monkeypatch):
    from backend.agents import tailor
    monkeypatch.setattr(tailor, "_resolve_profile", lambda uid: {"experience": [
        {"company": "Solution - Insurance and Financial Agency"}, {"company": "GO-OUT"}]})
    cv = {"experience": [{"company": "Solution - Insurance & Financial Agency"},
                         {"company": "go-out"}, {"company": "Northwind"}]}
    out = tailor._restore_company_names(cv, "u")
    assert [e["company"] for e in out["experience"]] == [
        "Solution - Insurance and Financial Agency", "GO-OUT", "Northwind"]


# ── Bullets in the 96-159 gap are fixed in code (2026-12-05) ─────────────────

def _llm_returning(text):
    class R:
        pass
    r = R(); r.text = text

    async def fake(**kw):
        fake.calls.append(kw)
        return r
    fake.calls = []
    return fake


def test_only_bullets_in_the_gap_go_to_the_length_pass(monkeypatch):
    from backend.agents import tailor
    gap = "Secured exclusivity agreements with 30+ at-risk accounts through direct commercial negotiations, protecting retention."
    short = "Led a team of 7 across customer service and partnerships."
    fixed = "Secured exclusivity agreements with 30+ at-risk accounts, protecting retention."
    fake = _llm_returning('{"bullets": [{"id": "e0.0", "text": "%s"}]}' % fixed)
    monkeypatch.setattr(tailor, "call_llm", fake)
    cv = {"experience": [{"bullets": [gap, short]}]}
    out = asyncio.run(tailor._fix_bullet_lengths(cv, "30+ accounts", "u"))
    assert out["experience"][0]["bullets"] == [fixed, short]
    assert "e0.0" in fake.calls[0]["messages"][0]["content"]
    assert short not in fake.calls[0]["messages"][0]["content"]


def test_no_call_when_every_bullet_is_one_line_or_two_full():
    from backend.agents import tailor
    cv = {"experience": [{"bullets": ["x" * 90, "y" * 170]}]}
    assert asyncio.run(tailor._fix_bullet_lengths(cv, "", "u")) == cv


@pytest.mark.parametrize("text", [
    "z" * 120,                                                    # still in the gap
    "Secured exclusivity agreements with 45 accounts, protecting retention.",  # 45 is not in the profile
])
def test_a_rewrite_out_of_range_or_with_a_new_number_is_not_kept(monkeypatch, text):
    from backend.agents import tailor
    gap = "Secured exclusivity agreements with 30+ at-risk accounts through direct commercial negotiations, protecting retention."
    monkeypatch.setattr(tailor, "call_llm", _llm_returning('{"bullets": [{"id": "e0.0", "text": "%s"}]}' % text))
    cv = {"experience": [{"bullets": [gap]}]}
    assert asyncio.run(tailor._fix_bullet_lengths(cv, "30+ accounts", "u"))["experience"][0]["bullets"] == [gap]


# ── Company on its own line for every entry, or for none (2026-12-05) ────────

def test_one_long_company_puts_every_company_on_the_dates_line():
    docx = pytest.importorskip("docx")
    from backend.services.docx_builder import build_docx
    cv = {**_CV, "experience": [
        {"role": "Team Manager - Partnerships & Customer Service", "company": "GO-OUT", "dates": "2025 - 2026",
         "bullets": ["Led a team of 7."]},
        {"role": "Marketing & Product Design Intern and Partnerships Coordinator",
         "company": "Microsoft x Reichman University x Tel Aviv Museum of Art", "dates": "2022 - 2023",
         "bullets": ["Ran UX reviews."]}]}
    texts = [p.text for p in docx.Document(io.BytesIO(build_docx(cv, user_id="u", contact=_CONTACT))).paragraphs]
    assert "GO-OUT | 2025 - 2026" in texts
    assert "Microsoft x Reichman University x Tel Aviv Museum of Art | 2022 - 2023" in texts
    assert "Team Manager - Partnerships & Customer Service" in texts


def test_short_companies_stay_beside_the_role():
    docx = pytest.importorskip("docx")
    from backend.services.docx_builder import build_docx
    texts = [p.text for p in docx.Document(io.BytesIO(build_docx(_CV, user_id="u", contact=_CONTACT))).paragraphs]
    assert "Team Manager - Partnerships & Customer Service | GO-OUT" in texts
