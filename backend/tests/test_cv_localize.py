"""
Hebrew localization pass (services/cv_localize.py). A Hebrew CV kept English
role titles, skills and education because the main prompt mirrors an English
job description; this pass turns the whole CV into Israeli-market Hebrew and
is rejected if it changes a fact.
"""
import copy
import json
from types import SimpleNamespace

import pytest

from backend.services import cv_localize
from backend.services.cv_localize import localize_cv_to_hebrew, validate_localization

CV = {
    "header": {"target_title": "Junior Technical Implementation Specialist"},
    "summary": "Implementation specialist managing Onboarding for 1,000 B2B SaaS accounts.",
    "experience": [{"role": "Customer Success & Partnerships Team Lead", "company": "GO-OUT", "dates": "2023 - 2026",
                    "bullets": ["Led UAT cycles and QA sign-off for 12 releases.", "Managed 30 partners."]}],
    "education": [{"degree": "B.A. Business Administration", "institution": "Reichman University", "dates": "2020 - 2023"}],
    "skills": {"categories": [{"label": "Tools & Systems", "items": ["Jira", "Postman"]}]},
    "languages": [{"language": "Hebrew", "level": "Native"}],
}


def _hebrew(cv):
    he = copy.deepcopy(cv)
    he["header"]["target_title"] = "מומחה/ית הטמעה טכנולוגית"
    he["summary"] = "מומחה/ית הטמעה המנהל/ת תהליכי Onboarding עבור 1,000 לקוחות B2B SaaS."
    he["experience"][0]["role"] = "ראש צוות Customer Success ושותפויות"
    he["experience"][0]["bullets"] = ["הובלתי מחזורי UAT ואישור QA עבור 12 גרסאות.", "ניהלתי 30 שותפים."]
    he["education"][0].update(degree="תואר ראשון (B.A.) במנהל עסקים", institution="אוניברסיטת רייכמן")
    he["skills"]["categories"][0]["label"] = "כלים ומערכות"
    return he


def _model_returns(monkeypatch, payload):
    seen = {}

    async def fake(**kw):
        seen.update(kw)
        return SimpleNamespace(text=json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload)
    monkeypatch.setattr("backend.services.llm_client.call_llm", fake)
    return seen


async def test_a_faithful_hebrew_version_is_used(monkeypatch):
    seen = _model_returns(monkeypatch, _hebrew(CV))
    out = await localize_cv_to_hebrew(CV, "jd", ["onboarding", "uat"], gender=None)
    assert out["experience"][0]["role"].startswith("ראש צוות")
    assert out["education"][0]["institution"] == "אוניברסיטת רייכמן"
    assert out["languages"] == CV["languages"]
    assert "KEY_TERMS (keep in English): onboarding, uat" in seen["messages"][0]["content"]
    assert "do not guess" in seen["system"]


async def test_a_version_that_changes_a_number_is_rejected(monkeypatch):
    bad = _hebrew(CV)
    bad["experience"][0]["bullets"][0] = "הובלתי מחזורי UAT עבור 15 גרסאות."
    _model_returns(monkeypatch, bad)
    assert await localize_cv_to_hebrew(CV, "jd", []) == CV


async def test_a_version_that_drops_a_bullet_or_renames_a_company_is_rejected(monkeypatch):
    dropped = _hebrew(CV)
    dropped["experience"][0]["bullets"].pop()
    assert validate_localization(CV, dropped).startswith("structure")
    # A company may take its Hebrew name (founder, 2026-12-04); the prompt,
    # not this check, keeps a name with no Hebrew form as written.
    hebrew_name = _hebrew(CV)
    hebrew_name["experience"][0]["company"] = "גו-אאוט"
    assert validate_localization(CV, hebrew_name) is None
    renamed = _hebrew(CV)
    renamed["experience"][0]["company"] = "Another Company Ltd"
    assert validate_localization(CV, renamed) == "companies changed"


async def test_a_model_failure_keeps_the_cv(monkeypatch):
    _model_returns(monkeypatch, "not json at all")
    assert await localize_cv_to_hebrew(CV, "jd", []) == CV


def test_gender_choice_reaches_the_prompt():
    assert "feminine" in cv_localize._GENDER_RULES["f"] and "masculine" in cv_localize._GENDER_RULES["m"]


async def test_tailor_passes_the_jd_keywords_the_cv_already_has(monkeypatch):
    from backend.agents import tailor
    captured = {}

    async def fake_localize(cv, jd, terms, **kw):
        captured["terms"] = terms
        return cv
    monkeypatch.setattr("backend.services.cv_localize.localize_cv_to_hebrew", fake_localize)
    monkeypatch.setattr("backend.services.match_score_service._extract_jd_keywords",
                        lambda jd: {"uat", "onboarding", "kubernetes"})
    await tailor._localize_hebrew(CV, "jd", "u1", None)
    assert captured["terms"] == ["onboarding", "uat"], "only terms the CV already contains"


async def test_long_dashes_from_the_hebrew_pass_are_scrubbed(monkeypatch):
    """The AI-marker scrub ran before this pass, so a dash the Hebrew model
    wrote reached the PDF. The localized output is scrubbed itself now."""
    he = _hebrew(CV)
    he["summary"] = "מומחה/ית הטמעה — מנהל/ת תהליכי Onboarding עבור 1,000 לקוחות B2B SaaS."
    he["experience"][0]["bullets"][0] = "הובלתי מחזורי UAT – ואישור QA עבור 12 גרסאות."
    _model_returns(monkeypatch, he)
    out = await localize_cv_to_hebrew(CV, "jd", [])
    text = json.dumps(out, ensure_ascii=False)
    assert "—" not in text and "–" not in text
    assert "1,000" in out["summary"] and "12" in out["experience"][0]["bullets"][0]


def test_the_hebrew_prompt_itself_carries_no_long_dashes():
    """Long dashes in the instructions invite long dashes in the output."""
    for text in (cv_localize._SYSTEM, *cv_localize._GENDER_RULES.values()):
        assert "—" not in text and "–" not in text
    assert "תקציר" in cv_localize._SYSTEM and "תמצית" not in cv_localize._SYSTEM


def test_national_service_is_kept_as_national_service():
    assert "שירות לאומי" in cv_localize._SYSTEM


def test_line_form_is_chosen_per_line_not_one_fixed_form():
    """Israeli recruiters write scope as verbal nouns ("ניהול", "הטמעת") and
    keep first person for a result the candidate drove (AllJobs, Drushim,
    Manpower; research doc 06 section 48). No single form for every line."""
    s = cv_localize._SYSTEM
    assert "start with a first-person past-tense verb" not in s
    assert "verbal noun" in s and "This is the default" in s
    assert "first-person past" in s and "never third person" in s


def test_the_hebrew_pass_translates_without_enlarging_a_claim():
    """Stage 7 benchmark, p12: "Deploy with Docker and GitHub Actions to AWS"
    came out of this pass as "הקמת תהליכי CI/CD" (built CI/CD processes).
    The pass must keep each claim at its size and not add JD keywords to
    lines that do not already say that work."""
    s = cv_localize._SYSTEM
    assert "SAME CLAIM, SAME SIZE" in s
    assert "never add a claim" in s
    assert "never \"הקמת תהליכי CI/CD\"" in s
    assert "never add one to a line" in s
    assert "packed with the job's key terms" not in s
