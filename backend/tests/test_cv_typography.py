"""
Type size and margins of the exported CV, in every template (founder's rules
of 2026-12-04, from the CV rulebook, rules ג8-ג10):
  - body text 10pt to 11pt; dates and labels never under 9.5pt; headings at
    most 14pt and the name at most 22pt, header and body scaled together;
  - a CV too long for 10pt loses bullets of its oldest roles, not text size;
  - text at least 1.27 cm from the page edges.
Measured on the PDF's own text layer, the way a reader or a parser sees it.
"""
import asyncio
from collections import Counter

import fitz  # pymupdf
import pytest

from backend.services import pdf_builder
from backend.services.pdf_builder import TEMPLATE_REGISTRY, build_pdf

TEMPLATE_IDS = [t["id"] for t in TEMPLATE_REGISTRY]
CM_127 = 36.0  # 1.27 cm in points

CONTACT = {"name": "Test Candidate", "email": "candidate@example.com",
           "phone": "+972-50-000-0000", "linkedin": "linkedin.com/in/example",
           "location": "Tel Aviv, Israel"}

SHORT_CV = {
    "header": {"full_name": "Test Candidate", "target_title": "Customer Success Manager"},
    "summary": "Customer Success professional managing portfolios of 300+ B2B accounts.",
    "experience": [
        {"company": "Northwind Trading", "role": "Customer Success Team Lead", "dates": "2023 - 2026",
         "bullets": ["Led onboarding for 1,000+ B2B client accounts.",
                     "Prevented churn by re-engaging at-risk enterprise accounts."]},
    ],
    "education": [{"degree": "B.A. Business Administration", "institution": "Reichman University",
                   "dates": "2020 - 2023"}],
    "skills": {"categories": [{"label": "Tools", "items": ["Salesforce", "Jira", "SQL"]}]},
    "languages": [{"language": "Hebrew", "level": "Native"}, {"language": "English", "level": "Fluent"}],
}

_BULLET = "Ran the weekly {n} review across support, sales and product, and cut the open backlog by a third in a quarter."
LONG_CV = {
    **SHORT_CV,
    "summary": " ".join(["Operations leader across support, logistics and customer success teams."] * 4),
    "experience": [
        {"company": f"Company {i}", "role": f"Operations Role {i}", "dates": f"{2025 - 3 * i} - {2028 - 3 * i}",
         "bullets": [_BULLET.format(n=f"{i}.{j}") for j in range(6)]}
        for i in range(5)
    ],
}


@pytest.fixture(autouse=True)
def _stub_contact(monkeypatch):
    monkeypatch.setattr(pdf_builder, "_load_contact", lambda user_id: dict(CONTACT))


def _render(cv: dict, template_id: str) -> fitz.Document:
    pdf = asyncio.run(build_pdf(cv, template_id=template_id, user_id="test-user"))
    return fitz.open(stream=pdf, filetype="pdf")


def _spans(doc: fitz.Document) -> list[dict]:
    return [s for b in doc[0].get_text("dict")["blocks"] for l in b.get("lines", [])
            for s in l["spans"] if s["text"].strip()]


def _body_pt(spans: list[dict]) -> float:
    """The size most of the text is set in."""
    chars = Counter()
    for s in spans:
        chars[round(s["size"], 1)] += len(s["text"].strip())
    return chars.most_common(1)[0][0]


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
@pytest.mark.parametrize("cv", [SHORT_CV, LONG_CV], ids=["short", "long"])
def test_sizes_stay_inside_the_caps(template_id, cv):
    doc = _render(cv, template_id)
    spans = _spans(doc)
    assert len(doc) == 1
    assert 9.99 <= _body_pt(spans) <= 11.01, f"{template_id}: body {_body_pt(spans)}pt"
    sizes = [s["size"] for s in spans]
    assert min(sizes) >= 9.49, f"{template_id}: text at {min(sizes):.2f}pt"
    assert max(sizes) <= 22.01, f"{template_id}: text at {max(sizes):.2f}pt"
    # The name may come out as one span per word or, letter-spaced (Espresso),
    # one per letter, in capitals: CI's fonts split it letter by letter.
    is_name = lambda s: set(s["text"].lower().replace(" ", "")) <= set("testcandidate")
    name = [s["size"] for s in spans if is_name(s)]
    others = [s["size"] for s in spans if not is_name(s)]
    assert name and max(others) <= 14.01, f"{template_id}: heading at {max(others):.2f}pt"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_a_short_cv_grows_to_fill_the_page(template_id):
    spans = _spans(_render(SHORT_CV, template_id))
    assert _body_pt(spans) > 10.4, f"{template_id}: body stayed at {_body_pt(spans)}pt"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_a_long_cv_loses_old_bullets_not_text_size(template_id):
    text = _render(LONG_CV, template_id)[0].get_text()
    kept = sum(f"weekly {i}.{j} review" in text for i in range(5) for j in range(6))
    assert kept < 30, f"{template_id}: nothing was cut"
    # The latest role keeps its most relevant bullet; every role keeps one.
    assert "weekly 0.0 review" in text
    assert all(f"weekly {i}.0 review" in text for i in range(5)), f"{template_id}: a role lost every bullet"
    # Cuts come from the oldest role first.
    assert sum(f"weekly 4.{j} review" in text for j in range(6)) <= sum(f"weekly 0.{j} review" in text for j in range(6))


def _top_heavy_cv():
    line = "Coordinated cross-functional reviews with product, finance and operations leads to keep launches on schedule, item {}."
    return {**LONG_CV, "experience": [
        {"role": f"Role {i}", "company": "Company", "dates": f"{2025 - 2 * i} - {2026 - 2 * i}",
         "bullets": [line.format(f"{i}.{j}") for j in range(6 if i == 0 else 1)]}
        for i in range(5)],
        "military_service": {"role_title": "Bureau Clerk", "unit_type": "IDF", "dates": "2018 - 2020",
                             "key_responsibilities": [line.format(f"m.{j}") for j in range(3)]}}


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_the_latest_role_is_cut_last(template_id):
    """Ron's Cloudinary CV (2026-12-05) kept one bullet of its latest role
    while older roles kept theirs: the latest role is now cut last."""
    text = _render(_top_heavy_cv(), template_id)[0].get_text().replace("\n", " ")
    latest = sum(f"item 0.{j}." in text for j in range(6))
    service = sum(f"item m.{j}." in text for j in range(3))
    assert service < 3, f"{template_id}: nothing was cut; the test proves nothing"
    assert latest == 6 or service == 0, f"{template_id}: latest role cut to {latest} while {service} service bullet(s) stayed"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
@pytest.mark.parametrize("cv", [SHORT_CV, LONG_CV], ids=["short", "long"])
def test_sizes_stay_inside_the_caps(template_id, cv):
    doc = _render(cv, template_id)
    spans = _spans(doc)
    assert len(doc) == 1
    assert 9.99 <= _body_pt(spans) <= 11.01, f"{template_id}: body {_body_pt(spans)}pt"
    sizes = [s["size"] for s in spans]
    assert min(sizes) >= 9.49, f"{template_id}: text at {min(sizes):.2f}pt"
    assert max(sizes) <= 22.01, f"{template_id}: text at {max(sizes):.2f}pt"
    # The name may come out as one span per word or, letter-spaced (Espresso),
    # one per letter, in capitals: CI's fonts split it letter by letter.
    is_name = lambda s: set(s["text"].lower().replace(" ", "")) <= set("testcandidate")
    name = [s["size"] for s in spans if is_name(s)]
    others = [s["size"] for s in spans if not is_name(s)]
    assert name and max(others) <= 14.01, f"{template_id}: heading at {max(others):.2f}pt"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_a_short_cv_grows_to_fill_the_page(template_id):
    spans = _spans(_render(SHORT_CV, template_id))
    assert _body_pt(spans) > 10.4, f"{template_id}: body stayed at {_body_pt(spans)}pt"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_a_long_cv_loses_old_bullets_not_text_size(template_id):
    text = _render(LONG_CV, template_id)[0].get_text()
    kept = sum(f"weekly {i}.{j} review" in text for i in range(5) for j in range(6))
    assert kept < 30, f"{template_id}: nothing was cut"
    # The latest role keeps its most relevant bullet; every role keeps one.
    assert "weekly 0.0 review" in text
    assert all(f"weekly {i}.0 review" in text for i in range(5)), f"{template_id}: a role lost every bullet"
    # Cuts come from the oldest role first.
    assert sum(f"weekly 4.{j} review" in text for j in range(6)) <= sum(f"weekly 0.{j} review" in text for j in range(6))


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
@pytest.mark.parametrize("cv", [SHORT_CV, LONG_CV], ids=["short", "long"])
def test_text_keeps_1_27_cm_from_the_edges(template_id, cv):
    page = _render(cv, template_id)[0]
    blocks = [b for b in page.get_text("blocks") if b[4].strip()]
    left, right = min(b[0] for b in blocks), page.rect.width - max(b[2] for b in blocks)
    bottom = page.rect.height - max(b[3] for b in blocks)
    top_baseline = min(l["spans"][0]["origin"][1] for b in page.get_text("dict")["blocks"]
                       for l in b.get("lines", []) if l["spans"])
    assert min(left, right, bottom) >= CM_127 - 0.5, f"{template_id}: L{left:.1f} R{right:.1f} B{bottom:.1f}pt"
    # A glyph's box rises above its line, so the top is checked at the first
    # baseline: the name's letters start below the 1.27 cm line.
    assert top_baseline >= CM_127 + 10, f"{template_id}: first baseline at {top_baseline:.1f}pt"


@pytest.mark.parametrize("template_id", TEMPLATE_IDS)
def test_the_title_under_the_name_reads_as_a_heading(template_id):
    # Founder, 2026-12-04: the title under the name was too small (10-10.5pt
    # in three templates). Now at least 12pt, still under the 14pt cap.
    spans = _spans(_render(SHORT_CV, template_id))
    # Uppercase or letter-spaced titles come out as one span per word or letter.
    words = {"customer", "success", "manager"}
    title = [s["size"] for s in spans
             if s["text"].strip() and set(s["text"].lower().split()) <= words | set("customersuccessmanager")]
    assert title and 12.0 <= max(title) <= 14.01, f"{template_id}: title at {title}"
