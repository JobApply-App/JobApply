"""
No valid answer from the scorer model means no score.

Until 2026-12-05 every scorer failure (no key, provider error, unparseable
or invalid JSON) returned semantic=management=60 with llm_validated=True,
which the composite, the API and the stored score could not tell from a
real answer. Now the scorer raises MatchScoreUnavailable and callers keep
what they had: the feed leaves the stored score and retries, the routes
answer with an error the frontend already explains.

Pure tests: the model is faked.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from backend.services import match_score_service as svc
from backend.services.llm_client import LLMCallError, LLMResult

JD = """Senior Backend Engineer at Acme
We build payment systems for merchants across Israel and Europe, at scale, with a small team.
Requirements
- 5+ years of experience with Python
- Experience with PostgreSQL and Kubernetes
- Experience designing APIs that other teams build on, and owning them in production
Nice to have
- Experience with Kafka
- A background in fintech or payments
"""
CV = {"title": "Backend Engineer",
      "experience": [{"role": "Backend Engineer", "company": "Globex", "dates": "2019 - 2024",
                      "bullets": ["Built Python services on PostgreSQL"]}],
      "skills": {"categories": [{"label": "Tech", "items": ["Python", "PostgreSQL"]}]}}


def _reply(text: str) -> LLMResult:
    return LLMResult(text=text, model="m", input_tokens=None, output_tokens=None,
                     latency_ms=0.0, attempts=1, raw=None)


@pytest.fixture
def scorer_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("MATCH_SCORE_REUSE", "0")


@pytest.mark.parametrize("answer", [
    _reply("not json at all"),
    _reply('{"semantic_score": 250, "management_score": 70, "fit_brief": "x"}'),  # out of range
])
async def test_a_bad_answer_is_no_score(scorer_env, answer):
    with patch.object(svc, "call_llm", new=AsyncMock(return_value=answer)):
        with pytest.raises(svc.MatchScoreUnavailable):
            await svc._llm_dual_score(CV, JD, "Backend Engineer", "Acme", user_id="u")


async def test_a_failed_call_is_no_score(scorer_env):
    with patch.object(svc, "call_llm", new=AsyncMock(side_effect=LLMCallError("down"))):
        with pytest.raises(svc.MatchScoreUnavailable):
            await svc._llm_dual_score(CV, JD, "Backend Engineer", "Acme", user_id="u")


async def test_no_key_is_no_score(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(svc.MatchScoreUnavailable):
        await svc._llm_dual_score(CV, JD, "Backend Engineer", "Acme", user_id="u")


def test_a_cut_answer_needs_both_scores():
    """The regex repair used to fill a missing score with 60."""
    # Cut inside a list, so only the regex step can recover anything.
    assert svc._parse_json_robust('{"semantic_score": 72, "missing_critical_capabilities": ["a') is None
    both = svc._parse_json_robust(
        '{"semantic_score": 72, "management_score": 65, "missing_critical_capabilities": ["a')
    assert both is not None and (both["semantic_score"], both["management_score"]) == (72, 65)


# ── compute_match_score_async ─────────────────────────────────────────────────

class _Parsed:
    async def parse_and_format_jd(self, text):
        return type("R", (), {"formatted_text": text, "company_name": ""})()


async def _scores(*a, **k):
    return 70.0, 60.0, "A real brief.", [], {}, "same", "some"


async def _no_culture(*a, **k):
    return None, None, None, None


@pytest.fixture
def composite(monkeypatch):
    monkeypatch.setattr(svc, "JDParserAgent", _Parsed)
    monkeypatch.setattr(svc, "_compute_culture_fit", _no_culture)
    monkeypatch.setattr(svc, "_persist_score_audit", lambda *a, **k: None)


async def _score(**kw):
    return await svc.compute_match_score_async(
        CV, kw.pop("jd", JD), job_title="Backend Engineer", company_name="Acme",
        user_id="00000000-0000-0000-0000-000000000000", entity_scores=[], **kw)


async def test_the_composite_raises_rather_than_inventing_a_score(composite, monkeypatch):
    async def down(*a, **k):
        raise svc.MatchScoreUnavailable("down")
    monkeypatch.setattr(svc, "_llm_dual_score", down)
    with pytest.raises(svc.MatchScoreUnavailable):
        await _score()


async def test_the_basis_names_the_formula(composite, monkeypatch):
    monkeypatch.setattr(svc, "_llm_dual_score", _scores)

    full = await _score()
    assert full.score_basis == "structural" and full.llm_validated

    monkeypatch.setattr(svc, "_compute_structural", lambda *a, **k: None)
    fallback = await _score()
    assert fallback.score_basis == "ats_fallback"
    assert fallback.total == svc.finalize_composite(
        fallback.local_score, 70.0, 60.0, ats_base=fallback.ats_score,
        knockout_failed=fallback.knockout_failed)

    monkeypatch.setattr(svc, "_run_ats_engine", lambda *a, **k: None)
    assert (await _score()).score_basis == "llm_only"

    assert (await _score(jd="short")).score_basis == "thin_jd"
    fast = await svc.compute_match_score_async(CV, JD, run_llm_validation=False, user_id="u")
    assert fast.score_basis == "phase1"
    assert fast.as_dict()["score_basis"] == "phase1"
