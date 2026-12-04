"""
No word of a CV is cut (Ron's CVs, 2026-12-04): "Domain & Product
Collaboration" printed as "Domain & Product Collaborati", and the role "Team
Manager - Partnerships & Customer Success" lost "Success".

- The skill-label clean-up used rstrip("and "), which strips the LETTERS a, n
  and d, not the word: any label ending in those letters lost them.
- The role limit was 45 characters; that role is 46.
"""
import asyncio

import fitz  # pymupdf
import pytest

from backend.agents.tailor import _enforce_limits
from backend.models.cv import LIMITS
from backend.services import pdf_builder
from backend.services.pdf_builder import TEMPLATE_REGISTRY, build_pdf

RON = {
    "summary": "Customer Success leader experienced in establishing structured CS methodologies.",
    "experience": [{"company": "GO-OUT", "role": "Team Manager - Partnerships & Customer Success",
                    "dates": "2025 - 2026", "bullets": ["Built end-to-end CS onboarding workflows."]}],
    "military_service": {"role_title": "Battalion Staff Operations Coordinator", "unit_type": "IDF - Signal Corps",
                         "dates": "2018 - 2020", "key_responsibilities": ["Coordinated daily schedules."]},
    "education": [{"degree": "B.A. Business Administration & Digital Innovation",
                   "institution": "Reichman University", "dates": "2020 - 2023"}],
    "skills": {"categories": [
        {"label": "Customer Success & Account Management", "items": ["Customer Onboarding", "Client Retention"]},
        {"label": "Platforms & Tools", "items": ["Monday.com", "Payment Gateways"]},
        {"label": "Domain & Product Collaboration", "items": ["Financial Services Operations"]},
    ]},
    "languages": [{"language": "Hebrew", "level": "Native"}, {"language": "English", "level": "Fluent"}],
}


@pytest.mark.parametrize("label,expected", [
    ("Domain & Product Collaboration", "Domain & Product Collaboration"),
    ("Communication", "Communication"),
    ("Account Manager", "Account Manager"),
    ("Data and", "Data"),
    ("Sales &", "Sales"),
    ("Tools or", "Tools"),
    ("Brand", "Brand"),
])
def test_skill_labels_lose_only_a_trailing_joining_word(label, expected):
    out = _enforce_limits({"skills": {"categories": [{"label": label, "items": ["x"]}]}})
    assert out["skills"]["categories"][0]["label"] == expected


def test_a_46_character_role_keeps_every_word():
    out = _enforce_limits({"experience": RON["experience"]})
    assert out["experience"][0]["role"] == "Team Manager - Partnerships & Customer Success"


def test_every_word_reaches_the_pdf_whole(monkeypatch):
    monkeypatch.setattr(pdf_builder, "_load_contact", lambda uid: {
        "name": "Ron Morim", "email": "ron@example.com", "phone": "0540000000",
        "linkedin": "linkedin.com/in/ron-morim", "location": "Tel Aviv, Israel"})
    cv = _enforce_limits(dict(RON))
    words = {w for text in ("Team Manager - Partnerships & Customer Success",
                            "Domain & Product Collaboration", "Customer Success & Account Management",
                            "Battalion Staff Operations Coordinator",
                            "B.A. Business Administration & Digital Innovation")
             for w in text.lower().split()}
    for t in TEMPLATE_REGISTRY:
        pdf = asyncio.run(build_pdf(cv, template_id=t["id"], user_id="u"))
        text = " ".join(fitz.open(stream=pdf, filetype="pdf")[0].get_text().split())
        tokens = set(text.lower().replace(":", " ").split())   # some templates print labels in capitals
        assert words <= tokens, f'{t["id"]}: missing {sorted(words - tokens)}'
        assert "collaborati " not in text.lower() + " " and "collaborati:" not in text.lower()
