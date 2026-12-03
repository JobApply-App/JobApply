"""
Regression tests for the CV grounding repair path (2026-08-21).

Covers reground_bullets() (the LLM repair call, mocked — no real DB/LLM
needed) and GroundingGate.reground_and_filter() (the orchestration: check,
repair, re-verify, and only remove as the last resort).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from backend.services.cv_grounding import GroundingGate, reground_bullets
from backend.services.llm_client import LLMResult


def _llm_result(text: str) -> LLMResult:
    return LLMResult(text=text, model="test-model", input_tokens=None,
                      output_tokens=None, latency_ms=0.0, attempts=1, raw=None)


# ── reground_bullets() ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reground_bullets_returns_empty_for_no_input():
    assert await reground_bullets([], profile_text="anything", model="m", user_id="u", purpose="test") == {}


@pytest.mark.asyncio
async def test_reground_bullets_maps_original_to_rewrite():
    raw = '{"rewrites": [{"i": 1, "text": "Managed a growing engineering team"}]}'
    with patch("backend.services.llm_client.call_llm", new=AsyncMock(return_value=_llm_result(raw))):
        out = await reground_bullets(
            ["Managed a team of 47 engineers at Initech"],
            profile_text="Worked as an engineering manager.",
            model="m", user_id="u", purpose="test",
        )
    assert out == {"Managed a team of 47 engineers at Initech": "Managed a growing engineering team"}


@pytest.mark.asyncio
async def test_reground_bullets_omits_index_the_model_declined():
    # Two bullets sent, model only returns a rewrite for #2 — #1 must be absent.
    raw = '{"rewrites": [{"i": 2, "text": "Delivered the project on schedule"}]}'
    with patch("backend.services.llm_client.call_llm", new=AsyncMock(return_value=_llm_result(raw))):
        out = await reground_bullets(
            ["Grew revenue by 300%", "Delivered the project 3 weeks early"],
            profile_text="Delivered projects on schedule.",
            model="m", user_id="u", purpose="test",
        )
    assert "Grew revenue by 300%" not in out
    assert out["Delivered the project 3 weeks early"] == "Delivered the project on schedule"


@pytest.mark.asyncio
async def test_reground_bullets_returns_empty_on_unparseable_json():
    with patch("backend.services.llm_client.call_llm", new=AsyncMock(return_value=_llm_result("not json at all"))):
        out = await reground_bullets(["some bullet"], profile_text="x", model="m", user_id="u", purpose="test")
    assert out == {}


# ── GroundingGate.reground_and_filter() ─────────────────────────────────────

def _cv(bullets: list[str]) -> dict:
    return {"experience": [{"role": "Engineer", "company": "Acme", "bullets": bullets}]}


@pytest.mark.asyncio
async def test_reground_and_filter_leaves_clean_cv_untouched():
    gate = GroundingGate({"acme", "47"}, context="test")
    cv_data = _cv(["Worked at Acme managing 47 people"])
    out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")
    assert out["experience"][0]["bullets"] == ["Worked at Acme managing 47 people"]
    assert report.flagged_count == 0
    assert report.rewritten == 0
    assert report.removed == 0


@pytest.mark.asyncio
async def test_reground_and_filter_rewrites_a_flagged_bullet():
    # Corpus supports "acme" but not "999" — the bullet should get repaired,
    # not deleted, since the rewrite below re-verifies clean against the corpus.
    gate = GroundingGate({"acme"}, context="test")
    cv_data = _cv(["Grew Acme's revenue by 999%"])

    raw = '{"rewrites": [{"i": 1, "text": "Grew Acme'"'"'s revenue significantly"}]}'
    with patch("backend.services.llm_client.call_llm", new=AsyncMock(return_value=_llm_result(raw))), \
         patch("backend.services.user_profile.build_full_text", return_value="Worked at Acme."):
        out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")

    assert out["experience"][0]["bullets"] == ["Grew Acme's revenue significantly"]
    assert report.flagged_count == 1
    assert report.rewritten == 1
    assert report.removed == 0


@pytest.mark.asyncio
async def test_reground_and_filter_removes_when_rewrite_still_fails_verification():
    # The "repaired" bullet the model returns still contains an unverifiable
    # number — the invariant (never ship a fabrication) means this must be
    # removed, not shipped just because a rewrite was attempted.
    gate = GroundingGate({"acme"}, context="test")
    cv_data = _cv(["Grew Acme's revenue by 999%"])

    raw = '{"rewrites": [{"i": 1, "text": "Grew Acme'"'"'s revenue by 999% still"}]}'
    with patch("backend.services.llm_client.call_llm", new=AsyncMock(return_value=_llm_result(raw))), \
         patch("backend.services.user_profile.build_full_text", return_value="Worked at Acme."):
        out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")

    assert out["experience"][0]["bullets"] == []
    assert report.rewritten == 0
    assert report.removed == 1
    assert "999" in report.user_notice() or "removed" in report.user_notice()


@pytest.mark.asyncio
async def test_reground_and_filter_removes_when_repair_call_raises():
    # A hard failure in the repair path (network error, etc.) must fall back
    # to removal — the safe side — never leave the unverified bullet in place.
    gate = GroundingGate({"acme"}, context="test")
    cv_data = _cv(["Grew Acme's revenue by 999%"])

    with patch("backend.services.llm_client.call_llm", new=AsyncMock(side_effect=RuntimeError("boom"))), \
         patch("backend.services.user_profile.build_full_text", return_value="Worked at Acme."):
        out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")

    assert out["experience"][0]["bullets"] == []
    assert report.removed == 1


@pytest.mark.asyncio
async def test_reground_and_filter_removes_when_profile_text_unavailable():
    gate = GroundingGate({"acme"}, context="test")
    cv_data = _cv(["Grew Acme's revenue by 999%"])

    with patch("backend.services.user_profile.build_full_text", side_effect=RuntimeError("no profile")):
        out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")

    assert out["experience"][0]["bullets"] == []
    assert report.removed == 1


@pytest.mark.asyncio
async def test_reground_and_filter_empty_corpus_skips_entirely():
    gate = GroundingGate(set(), context="test")
    cv_data = _cv(["Grew Acme's revenue by 999%"])
    out, report = await gate.reground_and_filter(cv_data, user_id="u", model="m")
    assert out["experience"][0]["bullets"] == ["Grew Acme's revenue by 999%"]
    assert report.checked == 0


def test_months_are_not_millions():
    """"5 months" was read as "5m", so a Hebrew "5 חודשים" was deleted as unverified."""
    from backend.services.cv_grounding import extract_literals
    assert "5" in extract_literals("Cleared a backlog of 5 months in the first 6 weeks")
    assert extract_literals("סגירת פיגור של 5 חודשים") <= extract_literals("a backlog of 5 months")
    assert "5m" in extract_literals("a budget of 5M NIS")
    # One amount, three spellings.
    assert (extract_literals("$2.1M") == extract_literals("worth 2.1 million dollars")
            == extract_literals("בשווי 2.1 מיליון דולר") == {"2.1m"})
    assert "40%" in extract_literals("raised throughput by 40%")
    assert extract_literals("Reached 93% renewal in 2021.") == {"93%", "2021"}


@pytest.mark.asyncio
async def test_prose_after_the_json_does_not_lose_the_rewrites():
    reply = ('{"rewrites": [{"i": 1, "text": "first try"}]}\n\nWait, let me re-examine.\n'
             '```json\n{"rewrites": [{"i": 1, "text": "Cut late deliveries"}]}\n```\nDone {ok}.')
    with patch("backend.services.llm_client.call_llm", AsyncMock(return_value=_llm_result(reply))):
        out = await reground_bullets(["bad"], profile_text="p", model="m", user_id="u", purpose="t")
    assert out == {"bad": "Cut late deliveries"}


def test_the_profiles_own_words_and_initials_are_supported(monkeypatch):
    from backend.services import cv_grounding, user_profile
    monkeypatch.setattr(user_profile, "build_full_text", lambda uid: (
        "Net revenue retention of 108% through renewals\n"
        "Run quarterly business reviews; recovery plans with the account executive"))
    corpus = cv_grounding.build_corpus("u1")
    for ok in ("Reached NRR of 108%", "Run QBRs with clients", "Plans with the Account Executive"):
        assert extract_unknown(ok, corpus) == set(), ok
    for bad in ("Reached NRR of 120%", "Used Salesforce daily", "Cut churn with HubSpot"):
        assert extract_unknown(bad, corpus), bad


def extract_unknown(text, corpus):
    from backend.services.cv_grounding import extract_literals
    return extract_literals(text) - corpus
