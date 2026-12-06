"""
Hebrew CVs and the Word (DOCX) download (founder, 2026-12-04).

- A Hebrew CV reads right to left from its first line: the name as the user
  wrote it in Hebrew, an Israeli city in Hebrew, "היום" for an open role, a
  Hebrew skills label. English pieces had made it read left to right.
- The DOCX is the same CV for application forms: Hebrew text keeps its
  reading order in it (our Chromium PDFs extract scrambled), and every Hebrew
  paragraph is right to left and aligned right.
- The Hebrew name is asked once, before the first Hebrew CV, with a
  suggested spelling to confirm.
"""
from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from urllib.parse import unquote

import fitz  # pymupdf
import pytest
from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient

import backend.api.routes.resumes as resumes_mod
from backend.agents import tailor
from backend.services import cv_localize, pdf_builder
from backend.services.docx_builder import build_docx
from backend.services.pdf_builder import build_pdf, localize_contact

CONTACT = {"name": "Maya Dabush", "name_he": "מאיה דבוש", "email": "maya@example.com",
           "phone": "050-555-0106", "linkedin": "", "location": "Beer Sheva, Israel"}

HE_CV = {
    "header": {"target_title": "ראש צוות שימור לקוחות"},
    "summary": "ראש צוות שימור לקוחות עם ניסיון בניהול 14 נציגים במוקד תקשורת.",
    "experience": [
        {"company": "Telnora", "role": "ראש צוות שימור לקוחות", "dates": "2021 - Present",
         "bullets": ["מנהלת צוות של 14 נציגים במוקד טלקום.", "העלתה את שביעות הרצון מ-4.1 ל-4.5."]},
        {"company": "Almog Fashion", "role": "מוכרת", "dates": "2015 - 2017",
         "bullets": ["הובילה את מכירות החנות ב-5 מתוך 12 חודשים."]},
    ],
    "education": [{"degree": "תעודת בגרות מלאה", "institution": "מקיף ג׳, באר שבע", "dates": "2009 - 2012"}],
    "skills": {"categories": [{"label": "Core Skills", "items": ["CRM", "שימור לקוחות", "Excel"]}]},
    "languages": [{"language": "Hebrew", "level": "Native"}, {"language": "English", "level": "Fluent"}],
}

EN_CV = {
    "header": {"target_title": "Customer Success Manager"},
    "summary": "Customer Success Manager managing $2.1M ARR portfolios.",
    "experience": [{"company": "Tallow CRM", "role": "Customer Success Manager", "dates": "2022 - Present",
                    "bullets": ["Managed 45 mid-market accounts."]}],
    "education": [], "skills": {"categories": [{"label": "Core Skills", "items": ["Gainsight"]}]},
    "languages": [{"language": "English", "level": "Fluent"}],
}


@pytest.fixture(autouse=True)
def _stub_contact(monkeypatch):
    monkeypatch.setattr(pdf_builder, "_load_contact", lambda user_id: dict(CONTACT))


# ── The contact block in the CV's language ───────────────────────────────────

def test_hebrew_cv_uses_the_hebrew_name_and_city():
    he = localize_contact(CONTACT, "he")
    assert he["name"] == "מאיה דבוש"
    assert he["location"] == "באר שבע, ישראל"
    assert he["email"] == CONTACT["email"]


def test_english_cv_keeps_the_english_contact():
    assert localize_contact(CONTACT, "en") == CONTACT


def test_no_hebrew_name_keeps_the_profile_name():
    assert localize_contact({**CONTACT, "name_he": ""}, "he")["name"] == "Maya Dabush"


def test_open_role_ends_today_in_hebrew():
    assert pdf_builder._format_year_range("2021 - Present", "היום") == "2021 - היום"
    assert pdf_builder._format_year_range("2021 - Present") == "2021 - Present"


def test_english_skills_label_is_hebrew_on_a_hebrew_cv():
    assert pdf_builder.skill_label("Core Skills", "he") == "כישורי ליבה"
    assert pdf_builder.skill_label("Core Skills", "en") == "Core Skills"
    assert pdf_builder.skill_label("ניהול", "he") == "ניהול"


def test_hebrew_pdf_has_no_english_frame():
    pdf = asyncio.run(build_pdf(HE_CV, template_id="ats_clean", user_id="u1", cv_locale="he"))
    text = fitz.open(stream=pdf, filetype="pdf")[0].get_text()
    # PyMuPDF reverses Hebrew word order, so check word by word.
    for word in ("מאיה", "דבוש", "היום", "ישראל", "כישורי"):
        assert word in text, word
    for english in ("Maya", "Dabush", "Present", "Beer Sheva", "Core Skills"):
        assert english not in text, english


# ── DOCX ─────────────────────────────────────────────────────────────────────

def _docx(cv, **kw):
    return Document(io.BytesIO(build_docx(cv, user_id="u1", **kw)))


def test_hebrew_docx_keeps_every_line_in_reading_order():
    doc = _docx(HE_CV)
    lines = [p.text for p in doc.paragraphs]
    assert lines[0] == "מאיה דבוש"
    assert "ראש צוות שימור לקוחות | Telnora" in lines
    assert "2021 - היום" in lines
    assert "מנהלת צוות של 14 נציגים במוקד טלקום." in lines
    assert "כישורי ליבה: CRM, שימור לקוחות, Excel" in lines
    assert "עברית: שפת אם" in lines
    assert any("באר שבע, ישראל" in line for line in lines)


def test_every_hebrew_paragraph_is_right_to_left_and_aligned_right():
    doc = _docx(HE_CV)
    for p in doc.paragraphs:
        ppr = p._p.pPr
        assert ppr is not None and ppr.find(qn("w:bidi")) is not None, p.text
        assert ppr.find(qn("w:jc")).get(qn("w:val")) == "right", p.text
    assert doc.sections[0]._sectPr.find(qn("w:bidi")) is not None


def test_english_docx_is_left_to_right():
    doc = _docx(EN_CV)
    assert doc.paragraphs[0].text == "Maya Dabush"
    assert all(p._p.pPr is None or p._p.pPr.find(qn("w:bidi")) is None for p in doc.paragraphs)
    assert "2022 - Present" in [p.text for p in doc.paragraphs]


def test_docx_never_writes_not_bold():
    # Some readers (macOS Quick Look) take any <w:b> as bold.
    xml = build_docx(HE_CV, user_id="u1")
    import zipfile
    body = zipfile.ZipFile(io.BytesIO(xml)).read("word/document.xml").decode()
    assert 'w:b w:val="0"' not in body and 'w:b w:val="false"' not in body


def test_docx_is_a4_with_room_at_the_edges():
    sec = _docx(EN_CV).sections[0]
    assert round(sec.page_width.cm, 1) == 21.0 and round(sec.page_height.cm, 1) == 29.7
    assert min(sec.left_margin.cm, sec.right_margin.cm, sec.top_margin.cm, sec.bottom_margin.cm) >= 1.27


def test_contact_never_comes_from_the_model():
    doc = _docx({**EN_CV, "email": "model@evil.example", "name": "Someone Else"})
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "model@evil.example" not in text and "Someone Else" not in text
    assert "maya@example.com" in text


@pytest.fixture()
def client(monkeypatch):
    from backend.api.deps import CurrentUser, get_current_user
    from backend.main import app
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(user_id="u1", email="maya@example.com")
    monkeypatch.setattr(resumes_mod, "get_profile", lambda uid: {"personal": {"name": "מאיה דבוש"}})
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_docx_route_downloads_a_word_file(client):
    res = client.post("/api/resumes/export-docx", json={"cv_data": HE_CV})
    assert res.status_code == 200
    assert res.headers["content-type"] == \
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    disposition = res.headers["content-disposition"]
    assert disposition.startswith("attachment")
    assert unquote(disposition.split("filename*=UTF-8''")[1]).endswith(".docx")
    assert Document(io.BytesIO(res.content)).paragraphs[0].text == "מאיה דבוש"


# ── Asking for the Hebrew name ───────────────────────────────────────────────

def _gaps(monkeypatch, personal, locale):
    monkeypatch.setattr(tailor, "_resolve_profile", lambda uid: {
        "personal": personal, "languages": [{"language": "Hebrew", "level": "Native"}]})
    return [g["id"] for g in tailor._core_profile_gaps("u1", locale)]


COMPLETE = {"name": "Maya Dabush", "phone": "1", "location": "Haifa", "linkedin": "x"}


def test_hebrew_name_is_asked_only_for_a_hebrew_cv(monkeypatch):
    assert _gaps(monkeypatch, COMPLETE, "he") == ["core_name_he"]
    assert _gaps(monkeypatch, COMPLETE, "en") == []
    assert _gaps(monkeypatch, {**COMPLETE, "name_he": "מאיה דבוש"}, "he") == []


def test_the_question_comes_with_a_suggested_spelling(monkeypatch):
    monkeypatch.setattr(tailor, "_resolve_profile", lambda uid: {"personal": COMPLETE})

    async def _suggest(name, *, user_id=None):
        assert name == "Maya Dabush"
        return "מאיה דבוש"
    monkeypatch.setattr(cv_localize, "suggest_hebrew_name", _suggest)
    gaps = asyncio.run(tailor._with_name_suggestion([dict(tailor._CORE_QUESTIONS["name_he"])], "u1"))
    assert gaps[0]["suggestion"] == "מאיה דבוש"


@pytest.mark.parametrize("reply,expected", [
    ("מאיה דבוש", "מאיה דבוש"),
    ('"אורנה ביטון"\n', "אורנה ביטון"),
    ("Maya Dabush", ""),                       # not Hebrew
    ("השם בעברית הוא: מאיה דבוש", ""),         # not just a name
])
def test_name_suggestion_accepts_only_a_plain_hebrew_name(monkeypatch, reply, expected):
    import backend.services.llm_client as llm

    async def _call(**kw):
        return SimpleNamespace(text=reply)
    monkeypatch.setattr(llm, "call_llm", _call)
    assert asyncio.run(cv_localize.suggest_hebrew_name("Maya Dabush")) == expected


def test_name_suggestion_failure_leaves_the_field_empty(monkeypatch):
    import backend.services.llm_client as llm

    async def _boom(**kw):
        raise RuntimeError("down")
    monkeypatch.setattr(llm, "call_llm", _boom)
    assert asyncio.run(cv_localize.suggest_hebrew_name("Maya Dabush")) == ""


# ── Company names stay as written ────────────────────────────────────────────

def _cv(company):
    return {"experience": [{"company": company, "dates": "2020 - 2022", "bullets": ["a"]}]}


@pytest.mark.parametrize("after", ["זריז הפצות", "Zariz Deliveries Ltd"])
def test_localization_never_renames_a_company(after):
    assert cv_localize.validate_localization(_cv("Zariz Deliveries"), _cv(after)) == "companies changed"


# ── Layout: contact details and the role | company bar (2026-12-04) ──────────

def _page_state(cv, template_id, locale, contact):
    """Where the contact block ended up, how its lines align, and which side
    of role / company the bar is on, as the browser laid the page out."""
    from playwright.async_api import async_playwright

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            html = pdf_builder.render_html(cv, template_id=template_id, user_id="u1",
                                           contact=contact, cv_locale=locale)
            await page.set_content(html, wait_until="networkidle")
            await page.wait_for_function("document.documentElement.hasAttribute('data-fit-scale')")
            state = await page.evaluate("""() => {
              const lines = [...document.querySelectorAll('.contact-line')].filter(l => l.textContent.trim());
              const role = document.querySelector('.entry-role'), company = document.querySelector('.entry-company');
              return {
                inSide: !!document.querySelector('.aside .side-contact'),
                edges: lines.map(l => { const r = document.createRange(); r.selectNodeContents(l);
                                        const b = r.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.right)]; }),
                roleBar: parseFloat(getComputedStyle(role).borderInlineEndWidth),
                ownLine: document.documentElement.getAttribute('data-fit-own-line') || '',
                companyBar: parseFloat(getComputedStyle(company).borderInlineStartWidth),
                companyBlock: getComputedStyle(company).display === 'block',
              };
            }""")
            await browser.close()
            return state
    return asyncio.run(run())


SHORT_CONTACT = {"name": "Maya Dabush", "name_he": "מאיה דבוש", "email": "maya@example.com",
                 "phone": "050-555-0106", "linkedin": "", "location": "Beer Sheva, Israel"}


def test_english_sage_puts_contact_at_the_top_of_the_side_column():
    state = _page_state(EN_CV, "sage", "en", SHORT_CONTACT)
    assert state["inSide"]
    assert len({left for left, _ in state["edges"]}) == 1, state["edges"]   # all start at the same edge


def test_hebrew_sage_keeps_contact_in_the_header_aligned_to_one_side():
    # In the side column, two of three extractors glued Hebrew contact lines
    # to the summary line beside them.
    state = _page_state(HE_CV, "sage", "he", SHORT_CONTACT)
    assert not state["inSide"]
    assert len({left for left, _ in state["edges"]}) == 1, state["edges"]


def test_a_contact_line_too_long_for_the_column_moves_to_the_header():
    long_mail = {**SHORT_CONTACT, "email": "maya.dabush.customer.success@example-company.co.il"}
    assert not _page_state(EN_CV, "sage", "en", long_mail)["inSide"]


@pytest.mark.parametrize("template_id", ["midnight", "sage"])
def test_stacked_contact_lines_align_to_one_side_in_hebrew(template_id):
    state = _page_state(HE_CV, template_id, "he", SHORT_CONTACT)
    assert len({left for left, _ in state["edges"]}) == 1, state["edges"]


@pytest.mark.parametrize("template_id", [t["id"] for t in pdf_builder.TEMPLATE_REGISTRY])
def test_the_bar_ends_the_role_not_starts_the_company(template_id):
    state = _page_state(EN_CV, template_id, "en", SHORT_CONTACT)
    # When a company has its own line (2026-12-05) there is no bar at all.
    assert state["companyBar"] == 0
    assert state["roleBar"] > 0 or ".entry-company" in state["ownLine"] or state["companyBlock"]


def _dangling_bars(cv, template_id):
    """Roles whose company starts a later line while the bar after the role
    still shows: 'Manager |' at a line end."""
    from playwright.async_api import async_playwright

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            html = pdf_builder.render_html(cv, template_id=template_id, user_id="u1",
                                           contact=SHORT_CONTACT, cv_locale="en")
            await page.set_content(html, wait_until="networkidle")
            await page.wait_for_function("document.documentElement.hasAttribute('data-fit-scale')")
            out = await page.evaluate("""() => [...document.querySelectorAll('.entry-company, .edu-institution')]
              .filter(org => org.textContent.trim() && org.previousElementSibling)
              .map(org => { const role = org.previousElementSibling;
                            const r = role.getClientRects(), o = org.getClientRects();
                            return {role: role.textContent.trim(),
                                    wraps: o[0].top - r[r.length - 1].top > 2,
                                    bar: parseFloat(getComputedStyle(role).borderInlineEndWidth)}; })
              .filter(e => e.wraps)""")
            cut = await page.evaluate("document.documentElement.getAttribute('data-fit-cut')")
            await browser.close()
            return out, cut
    return asyncio.run(run())


def _wrapping_cv():
    line = "Coordinated cross-functional reviews with product, finance and operations leads to keep launches on schedule, item {}."
    return {**EN_CV, "experience": [
        {"role": "Customer Success & Partnerships Manager", "company": "Northwind Logistics",
         "dates": f"{2025 - 2 * i} - {2026 - 2 * i}", "bullets": [line.format(f"{i}.{j}") for j in range(5)]}
        for i in range(4)]}


@pytest.mark.parametrize("template_id", [t["id"] for t in pdf_builder.TEMPLATE_REGISTRY])
def test_a_company_on_the_next_line_leaves_no_bar_behind(template_id):
    """Sage on Ron's Cloudinary CV (2026-12-06): bullets were cut, so the
    layout stayed inline, and 'Customer Success & Partnerships Manager |'
    ended its line with the company below."""
    wrapped, cut = _dangling_bars(_wrapping_cv(), template_id)
    assert [e["role"] for e in wrapped if e["bar"] > 0] == [], f"{template_id}: cut={cut}"


def _org_layout(cv, template_id):
    """Per company: does it start on its role's line, is any of its parts
    broken across lines, and was it split into parts at all."""
    from playwright.async_api import async_playwright

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            html = pdf_builder.render_html(cv, template_id=template_id, user_id="u1",
                                           contact=SHORT_CONTACT, cv_locale="en")
            await page.set_content(html, wait_until="networkidle")
            await page.wait_for_function("document.documentElement.hasAttribute('data-fit-scale')")
            out = await page.evaluate("""() => [...document.querySelectorAll('.entry-company')].map(org => {
              const r = org.previousElementSibling.getClientRects(), o = org.getClientRects();
              return {org: org.textContent,
                      besideRole: Math.abs(o[0].top - r[r.length - 1].top) <= 2,
                      split: org.hasAttribute('data-org-text'),
                      brokenPart: [...org.children].some(s => s.getClientRects().length > 1)}; })""")
            await browser.close()
            return out
    return asyncio.run(run())


JOINT = "Microsoft x Reichman University x Tel Aviv Museum of Art"
DASHED = "Solution - Insurance and Financial Agency"


def _joint_company_cv():
    cv = _wrapping_cv()
    cv["experience"][2] = {**cv["experience"][2], "role": "Marketing & Product Design Intern", "company": JOINT}
    cv["experience"][3] = {**cv["experience"][3], "role": "Insurance & Financial Referent", "company": DASHED}
    return cv


def test_a_long_joint_company_starts_beside_its_role_in_midnight():
    """Ron's Cloudinary CV (2026-12-06): the Microsoft program dropped to a
    line of its own while every other company sat beside its role. It now
    starts beside the role and breaks between its parts."""
    org = next(o for o in _org_layout(_joint_company_cv(), "midnight") if o["org"] == JOINT)
    assert org["besideRole"] and org["split"], org
    assert not org["brokenPart"], org


@pytest.mark.parametrize("template_id", [t["id"] for t in pdf_builder.TEMPLATE_REGISTRY])
def test_a_company_name_breaks_only_between_organisations(template_id):
    """'Solution -' alone at a line end read as broken: a dash is part of a
    name, so only x, /, | and + separate parts."""
    for org in _org_layout(_joint_company_cv(), template_id):
        assert org["org"] == JOINT or not org["split"], (template_id, org)
        assert not org["brokenPart"], (template_id, org)
