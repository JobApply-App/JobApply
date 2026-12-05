"""
The ATS base score reads the profile and the JD, never the job title.

Until 2026-12-05 compute_ats_match took a third term, 0.15 × the title proxy
(fixed product-manager/customer-success tiers that never read the profile).
When the structural dimensions failed, finalize_composite fell back to that
base, so the title carried about 6% of the match score, after the 2026-11-17
decision that it carries none once a real JD is read.

Pure tests: the scorer model and the profile store are faked.
"""
from __future__ import annotations

import pytest

from backend.services import ats_match_engine as ats
from backend.services import match_score_service as svc

JD = """Senior Backend Engineer at Acme
We build payment systems for merchants across Israel and Europe, at scale, with a small team.
Requirements
- 5+ years of experience with Python
- Experience with PostgreSQL and Kubernetes
- Experience designing APIs that other teams build on, and owning them in production
Nice to have
- Experience with Kafka
"""
CV = {"title": "Backend Engineer",
      "experience": [{"role": "Backend Engineer", "company": "Globex", "dates": "2019 - 2024",
                      "bullets": ["Built Python services on PostgreSQL, cutting latency 40%"]}],
      "skills": {"categories": [{"label": "Tech", "items": ["Python", "PostgreSQL"]}]}}
ENTITIES = [{"entity_name": "Python", "normalized_name": "python", "confidence_score": 85,
             "entity_type": "skill"}]


def test_base_is_competency_and_impact_only():
    r = ats.compute_ats_match(JD, ats.heuristic_structured_jd(JD), CV, ENTITIES)
    expected = 12 / 17 * r.competency_score + 5 / 17 * r.impact.score
    assert r.base_score == pytest.approx(expected, abs=0.1)


class _Parsed:
    async def parse_and_format_jd(self, text):
        return type("R", (), {"formatted_text": text, "company_name": ""})()


async def _scores(*a, **k):
    return 70.0, 60.0, "A real brief.", [], {}, "same", "some"


async def _no_culture(*a, **k):
    return None, None, None, None


async def test_the_job_title_does_not_move_the_ats_fallback_score(monkeypatch):
    monkeypatch.setattr(svc, "JDParserAgent", _Parsed)
    monkeypatch.setattr(svc, "_llm_dual_score", _scores)
    monkeypatch.setattr(svc, "_compute_culture_fit", _no_culture)
    monkeypatch.setattr(svc, "_persist_score_audit", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_compute_structural", lambda *a, **k: None)

    async def score(title):
        return await svc.compute_match_score_async(
            CV, JD, job_title=title, company_name="Acme",
            user_id="00000000-0000-0000-0000-000000000000", entity_scores=ENTITIES)

    pm, eng = await score("Senior Product Manager"), await score("Senior Backend Engineer")
    assert pm.score_basis == eng.score_basis == "ats_fallback"
    assert pm.local_score != eng.local_score          # the proxy itself still differs
    assert (pm.ats_score, pm.total) == (eng.ats_score, eng.total)
