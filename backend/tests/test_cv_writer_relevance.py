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
