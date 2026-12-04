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


# ── Every other place that cut text by characters (2026-12-04, second pass) ──

def test_pdf_short_fields_are_cut_at_a_space_never_inside_a_word():
    """_t() in pdf_builder was text[:limit]: a company or summary that skipped
    the writer's limits (the Live Editor) printed half a word."""
    from backend.services.pdf_builder import _t
    assert _t("Northwind Trading International Holdings", 35) == "Northwind Trading International"
    assert _t("Supercalifragilisticexpialidocious", 10) == "Supercalifragilisticexpialidocious"
    assert _t("Short", 35) == "Short"


def test_a_long_date_range_keeps_its_end():
    from backend.agents.tailor import _clip_dates
    assert _clip_dates("September 2021 - Present", 22) == "2021 - Present"
    assert _clip_dates("January 2019 - December 2022", 22) == "2019 - 2022"
    assert _clip_dates("2021 - 2023", 22) == "2021 - 2023"


def test_one_word_longer_than_the_limit_is_kept_whole():
    from backend.agents.tailor import _clip_word
    assert _clip_word("Interdisciplinarity", 10) == "Interdisciplinarity"
    assert _clip_word("Data Analyst", 12) == "Data Analyst"


@pytest.mark.parametrize("role,company,expected", [
    ("Data Analyst", "Etta", "Data Analyst at Etta"),
    ("Data Analyst", "", "Data Analyst"),
    ("", "Tata", "Tata"),
    ("", "", "this role"),
])
def test_steering_names_the_role_without_eating_letters(role, company, expected):
    """.strip(" at ") removed the letters a and t from both ends."""
    from types import SimpleNamespace
    from backend.services.ariel_steering_service import build_underfill_prompts
    cv = {"experience": [{"role": role, "company": company, "bullets": ["Did 3 things."]}]}
    [prompt] = build_underfill_prompts(cv, SimpleNamespace(final_fill=0.1), max_prompts=1)
    assert f"Your {expected} entry" in prompt.question


def test_no_strip_removes_letters_anywhere_in_the_backend():
    """str.strip("abc") removes the CHARACTERS a, b, c, not the word. A
    strip/rstrip/lstrip given two or more characters including a letter is
    that bug (a single one, like rstrip("Z") on a timestamp, is meant)."""
    import re, subprocess, pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    files = subprocess.run(["git", "ls-files", "backend/*.py"], cwd=root,
                           capture_output=True, text=True, check=True).stdout.split()
    files = [f for f in files if "/tests/" not in f]
    assert len(files) > 100, "the search space is real"
    call = re.compile(r"""\.[lr]?strip\(\s*(['"])(.*?)\1\s*\)""")
    bad = [f"{f}:{i}" for f in files
           for i, line in enumerate((root / f).read_text(errors="ignore").splitlines(), 1)
           if not line.lstrip().startswith("#")
           for m in call.finditer(line)
           if len(m.group(2)) > 1 and re.search(r"[A-Za-z]", m.group(2))]
    assert bad == []


# ── A company name reaches the page whole (Ron's CV, 2026-12-04) ──────────────
_LONG_COMPANY = "Microsoft x Reichman University x Tel Aviv Museum"   # 49 chars


def test_a_long_company_name_survives_the_writer_and_the_pdf():
    """The 35-char company limit dropped "Tel Aviv Museum" in the writer."""
    from backend.agents.tailor import _enforce_limits
    from backend.services.pdf_builder import _t
    from backend.models.cv import LIMITS
    cv = _enforce_limits({"experience": [{"role": "Marketing & Product Design Intern",
                                          "company": _LONG_COMPANY, "dates": "2022 - 2023",
                                          "bullets": ["Did a thing."]}]})
    assert cv["experience"][0]["company"] == _LONG_COMPANY
    assert _t(_LONG_COMPANY, LIMITS["exp_company"]) == _LONG_COMPANY


def test_a_copilot_edit_that_restores_a_long_company_name_is_accepted():
    """The same limit made the schema check reject Ron's Copilot fix."""
    from backend.services.cv_patch_service import apply_cv_patch
    cv = {"experience": [{"role": "Intern", "company": "Microsoft x Reichman University x",
                          "dates": "2022 - 2023", "bullets": ["Did a thing."]}]}
    res = apply_cv_patch(cv, [{"op": "replace", "path": "/experience/0/company", "value": _LONG_COMPANY}])
    assert res.ok, res.error
    assert res.cv_data["experience"][0]["company"] == _LONG_COMPANY
