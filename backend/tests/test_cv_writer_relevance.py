"""The CV writer allocates by relevance, picks themes, and sizes the summary by case.

Guards the 2026-11-29 changes from docs/research/11-cv-writer-gap-analysis.md:
the prompt contradicted itself on allocation (relevance in Step B, "most recent
role carries the most bullets" elsewhere), the code cut every role but the first
to 3 bullets, the summary was fixed at 360 chars with a forced number, and some
rules were written for one person.
"""
from __future__ import annotations

from backend.agents import tailor
from backend.models.cv import LIMITS

PROMPT = " ".join(tailor._SYSTEM_PROMPT.split())


def test_allocation_is_by_relevance_everywhere():
    assert "most recent role carries the most bullets" not in PROMPT
    assert "Primary (most recent) role" not in PROMPT
    assert "The most RELEVANT role carries the most bullets" in PROMPT
    assert "recency only breaks ties" in PROMPT


def test_relevance_is_the_same_work_not_shared_words():
    assert "Keyword overlap (0-4 pts)" not in PROMPT
    assert "Same work as the JD (0-4 pts)" in PROMPT


def test_the_goal_is_the_readers_question():
    assert "maximise ATS match score" not in PROMPT
    assert "has this person done THIS job?" in PROMPT


def test_the_writer_chooses_themes():
    assert "CHOOSE 2-3 THEMES" in PROMPT


def test_the_summary_length_depends_on_the_case():
    assert "MUST contain at least one concrete number" not in PROMPT
    assert "forward-looking signal" not in PROMPT
    assert "SUMMARY LENGTH" in PROMPT
    assert "STRANGER TEST" in PROMPT


def test_no_rules_written_for_one_person():
    assert "Perach" not in PROMPT
    assert "STRICTLY FORBID IN CS ROLES" not in PROMPT


def test_an_older_relevant_role_keeps_its_bullets():
    data = {"summary": "S.", "experience": [
        {"role": "Current", "company": "A", "dates": "2024 - Present", "bullets": ["a"]},
        {"role": "Older, relevant", "company": "B", "dates": "2019 - 2024",
         "bullets": [f"b{i}" for i in range(5)]},
    ]}
    out = tailor._enforce_limits(data)
    assert len(out["experience"][1]["bullets"]) == 5


def test_a_long_summary_for_a_pivot_is_not_cut():
    summary = ("Customer success manager moving into product management. " * 8).strip()[:480]
    summary = summary.rsplit(".", 1)[0] + "."
    out = tailor._enforce_limits({"summary": summary, "experience": []})
    assert out["summary"] == summary
    assert LIMITS["summary"] == tailor._LIM["summary"] == 500


def _role(name, n):
    return {"role": name, "company": name, "dates": "2020 - 2024",
            "bullets": [f"{name} bullet {i}" for i in range(n)]}


def test_the_most_relevant_role_can_carry_six_bullets():
    out = tailor._enforce_limits({"summary": "S.", "experience": [_role("A", 1), _role("B", 7)]})
    assert len(out["experience"][1]["bullets"]) == 6


def test_an_only_job_can_carry_eight_bullets():
    out = tailor._enforce_limits({"summary": "S.", "experience": [_role("A", 9)]})
    assert len(out["experience"][0]["bullets"]) == 8


def test_the_cv_never_carries_more_than_twelve_bullets_and_the_top_role_keeps_its_own():
    out = tailor._enforce_limits({"summary": "S.", "experience": [
        _role("A", 4), _role("B", 6), _role("C", 4)]})
    counts = [len(e["bullets"]) for e in out["experience"]]
    assert sum(counts) == 12
    assert counts[1] == 6
    assert min(counts) >= 1


def test_the_prompt_cuts_but_keeps_breadth():
    assert "CUT PASS" in PROMPT
    assert "BREADTH: up to 2 bullets" in PROMPT
    assert "never more than 12 bullets in the CV" in PROMPT


def test_a_missing_mandatory_requirement_gets_its_closest_true_evidence():
    assert "MANDATORY" in PROMPT and "closest TRUE evidence forward" in PROMPT


def test_no_years_of_experience_phrase():
    assert 'Never state "N years of experience"' in PROMPT


def test_a_bullet_is_one_line_or_two_full_lines():
    """Ron, 2026-12-05: no hard one-line rule (it can cut the message), but no
    bullet that leaves a word or two alone on its second line."""
    assert "up to 95 characters" in PROMPT and "160 to 200 characters" in PROMPT
    assert "96 to 159" in PROMPT
    assert "never more than 110 characters" not in PROMPT
    assert "70-100" not in PROMPT          # equal lengths read as machine-written
    assert LIMITS["exp_bullet"] == tailor._LIM["exp_bullet"] == 200


# ── Founder's decisions of 2026-12-03, from the second research report
#    (what professional writers and recruiters actually do) ──────────────────

def test_must_haves_replace_the_keyword_table():
    assert "5-8 MUST-HAVES" in PROMPT
    assert "KEYWORD TABLE" not in PROMPT and "K20" not in PROMPT


def test_only_numbers_that_matter_for_the_job():
    assert "that number is mandatory" not in PROMPT
    assert "Every stated number for a role is kept" not in PROMPT
    assert "never drop one from a bullet you keep" in PROMPT      # a stated result stays


def test_ordinary_verbs_are_allowed():
    assert "BANNED VERBS" not in PROMPT
    assert "spearheaded, leveraged, orchestrated, honed, streamlined" in PROMPT


def test_the_persona_follows_the_job_not_saas():
    assert "top-tier B2B SaaS" not in PROMPT
    assert "in the sector of the job below" in PROMPT


async def _tailor(monkeypatch, cv_data):
    """TailorAgent.tailor with a stubbed model; returns (cv, user message sent)."""
    import json
    from types import SimpleNamespace
    from backend.schemas.job import DetailedAnalysis, JobMatch

    profile = {"personal": {}, "education": [], "skills": [],
               "languages": [{"language": "Hebrew", "level": "Native"}, {"language": "English", "level": "Good"}],
               "experience": [
        {"company": "Shop", "role": "Manager", "period": "2005 - Present"},
        {"company": "Israeli Air Force", "role": "Technician", "period": "2000 - 2003", "kind": "military"}]}
    sent = {}

    async def fake_llm(**kw):
        sent["user"] = kw["messages"][0]["content"]
        return SimpleNamespace(text=json.dumps({"type": "cv", "cv_data": cv_data}))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(tailor, "call_llm", fake_llm)
    monkeypatch.setattr(tailor, "_resolve_profile", lambda uid: profile)
    monkeypatch.setattr(tailor, "_core_profile_gaps", lambda uid, *a: [])
    monkeypatch.setattr(tailor, "_build_entity_intelligence_block", lambda uid: "")
    job = JobMatch(job_id="j", title="Store Manager", company="Co", location="London", score=80.0,
                   confidence_score=0, culture_fit_score=0, trajectory_alignment="",
                   company_dna_inference="", investigation_points=[], reasons=[], jd_text="Run a store.",
                   detailed_analysis=DetailedAnalysis(strengths=[], critical_gaps=[], strategic_advice=[]),
                   user_id="u1")
    out = await tailor.TailorAgent("u1").tailor(job)
    return out["cv_data"], sent["user"]


async def test_military_left_out_on_purpose_stays_out_but_forgotten_comes_back(monkeypatch):
    base = {"summary": "S.", "experience": []}
    cv, _ = await _tailor(monkeypatch, {**base, "military_service": None})
    assert cv["military_service"] is None
    cv, _ = await _tailor(monkeypatch, dict(base))
    assert cv["military_service"]["role_title"] == "Technician"


async def test_the_request_carries_no_keyword_quota(monkeypatch):
    # The quota left the system prompt on 2026-11-20 but stayed in the user
    # message ("keyword coverage (>=16/20 required)") until 2026-12-03.
    _, user = await _tailor(monkeypatch, {"summary": "S.", "experience": []})
    assert "16/20" not in user and "coverage" not in user


# ── Defects found in the samples of 2026-12-03 ────────────────────────────────

def test_no_clause_the_profile_does_not_state():
    assert "from site selection through" in PROMPT and "while maintaining service levels" in PROMPT


def test_final_check_counts_length_order_and_officer():
    step5 = PROMPT.split("STEP 5")[1].split("HONESTY LINE")[0]
    assert "96 to 159" in step5 and "None over 200" in step5
    assert "latest role to the oldest" in step5
    assert "A one-line entry for an officer is an error" in step5


def test_a_career_break_stays_on_the_page():
    assert "or leave it out. Never give it an employer" not in PROMPT
    assert "unexplained gap in the dates" in PROMPT


def test_no_years_phrase_in_any_language():
    assert "חמש שנות ניסיון" in PROMPT


def test_several_service_entries_become_one():
    assert "Write them as ONE military_service entry" in PROMPT


def test_an_english_cv_is_english_even_for_a_hebrew_ad():
    assert "even when the job description" in tailor._output_language_directive("en")


def test_roles_run_latest_first():
    roles = [{"dates": "2016 - 2019"}, {"dates": "2024 - Present"}, {"dates": "2019 - 2024"}]
    assert [r["dates"] for r in tailor._latest_first(roles)] == ["2024 - Present", "2019 - 2024", "2016 - 2019"]
    undated = [{"dates": "2016 - 2019"}, {"dates": ""}, {"dates": "2024 - Present"}]
    assert tailor._latest_first(undated) == undated          # no guessing


async def test_service_written_under_experience_in_hebrew_is_moved_out(monkeypatch):
    # The model translated the unit name, so a name match missed it (p09).
    cv, _ = await _tailor(monkeypatch, {"summary": "S.", "experience": [
        {"role": "מנהל", "company": "Shop", "dates": "2005 - Present", "bullets": ["a"]},
        {"role": "טכנאי", "company": "חיל האוויר", "dates": "2000 - 2003", "bullets": ["b"]}]})
    assert [e["company"] for e in cv["experience"]] == ["Shop"]
    assert cv["military_service"]["role_title"] == "Technician"


async def test_every_language_in_the_profile_reaches_the_cv(monkeypatch):
    # Founder, 2026-12-03: two samples had no languages, one dropped English.
    cv, _ = await _tailor(monkeypatch, {"summary": "S.", "experience": [],
                                        "languages": [{"language": "Hebrew", "level": "Native"}]})
    assert cv["languages"] == [{"language": "Hebrew", "level": "Native"}, {"language": "English", "level": "Good"}]


def test_every_stored_level_has_a_hebrew_name():
    from backend.services.pdf_builder import _HE_LANGUAGE_LEVELS
    for level in ("Native", "Fluent", "Professional Working", "Limited Working", "Elementary", "Good"):
        assert level.lower() in _HE_LANGUAGE_LEVELS, level
