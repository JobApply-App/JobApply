"""
A Phase 1 total is a keyword count, not a match score, so it is never
stored as one.

Until 2026-12-05 two paths wrote _phase1().total as a job's real score
(score_is_proxy=False): s4 (force_rescore_all) for every job not fully
enriched, and POST /api/jobs/{id}/fetch-jd after fetching the JD. Phase 1 is
on its own 40/35/25 scale: 50-70 for a title-only JD, where Principle 4 asks
for 0.30 × the title proxy (~28), and about 98 for a job the composite put
at 67.
"""
from __future__ import annotations

from types import SimpleNamespace

from backend.services import feed_service
from backend.services.match_score_service import compute_local_proxy_score, finalize_composite

RICH = "We are hiring. " * 40


def _job(job_id, jd, fit_brief=None, title="Senior Product Manager"):
    return SimpleNamespace(job_id=job_id, jd_text=jd, fit_brief=fit_brief, title=title,
                           company="Acme", match_score=50.0, score_is_proxy=True)


async def test_s4_gives_thin_jds_the_principle_4_score_and_leaves_the_rest(monkeypatch):
    jobs = [
        _job("thin", "Senior Product Manager Acme"),
        _job("rich-unscored", RICH),
        _job("enriched", RICH, fit_brief="A real brief."),
        _job("dead", feed_service._HYDRATE_FAILED_SENTINEL),
    ]
    writes: list[tuple] = []
    monkeypatch.setattr(feed_service.job_store, "get_feed", lambda uid: jobs)
    monkeypatch.setattr(feed_service.job_store, "update_match_score",
                        lambda jid, uid, score, is_proxy=False: writes.append((jid, score, is_proxy)))

    assert await feed_service.force_rescore_all("u") == 1

    expected = finalize_composite(
        compute_local_proxy_score("Senior Product Manager", "Senior Product Manager Acme"),
        0.0, 0.0, thin_jd=True)
    assert writes == [("thin", expected, True)]
    assert expected < 30.0          # near the bottom until a real JD is scored


async def test_fetch_jd_stores_the_full_score_not_phase1(monkeypatch):
    from backend.api.routes import jobs as route

    job = SimpleNamespace(job_id="j1", apply_url="https://example.com/job", match_score=40.0,
                          score_is_proxy=True, user_id="u")
    stored = {"score": None, "proxy": True}

    def update_match_score(jid, uid, score, is_proxy=False):
        stored.update(score=score, proxy=is_proxy)

    async def enrich_one(user_id, only_job_id=None):
        # Stands in for s2 on one job: the full composite, written as real.
        update_match_score(only_job_id, user_id, 71.4, is_proxy=False)
        return 1

    monkeypatch.setattr(route.job_store, "get_by_id",
                        lambda jid, uid: SimpleNamespace(**{**vars(job), "match_score": stored["score"] or 40.0,
                                                            "score_is_proxy": stored["proxy"]}))
    monkeypatch.setattr(route.job_store, "update_jd_text", lambda *a: None)
    monkeypatch.setattr(route.job_store, "update_match_score", update_match_score)
    monkeypatch.setattr(route, "scrape_jd_text", lambda url: RICH)
    monkeypatch.setattr(route, "consume_daily_analysis", lambda uid: None)
    monkeypatch.setattr("backend.services.feed_service.refresh_user_scores", enrich_one)
    monkeypatch.setattr("backend.services.llm_client.providers_unavailable", lambda: False)
    monkeypatch.setattr("backend.services.jd_structure_service.structure_jd",
                        lambda *a, **k: _none())

    out = await route.fetch_single_jd("j1", user=SimpleNamespace(user_id="u"))
    assert (out.new_match_score, out.score_is_proxy) == (71.4, False)


async def test_fetch_jd_keeps_the_job_proxy_when_scoring_fails(monkeypatch):
    from backend.api.routes import jobs as route

    job = SimpleNamespace(job_id="j1", apply_url="https://example.com/job", match_score=40.0,
                          score_is_proxy=False, user_id="u")
    writes: list[tuple] = []

    async def failing(user_id, only_job_id=None):
        raise RuntimeError("provider down")

    monkeypatch.setattr(route.job_store, "get_by_id", lambda jid, uid: job)
    monkeypatch.setattr(route.job_store, "update_jd_text", lambda *a: None)
    monkeypatch.setattr(route.job_store, "update_match_score",
                        lambda jid, uid, score, is_proxy=False: writes.append((score, is_proxy)))
    monkeypatch.setattr(route, "scrape_jd_text", lambda url: RICH)
    monkeypatch.setattr(route, "consume_daily_analysis", lambda uid: None)
    monkeypatch.setattr("backend.services.feed_service.refresh_user_scores", failing)
    monkeypatch.setattr("backend.services.llm_client.providers_unavailable", lambda: False)
    monkeypatch.setattr("backend.services.jd_structure_service.structure_jd",
                        lambda *a, **k: _none())

    out = await route.fetch_single_jd("j1", user=SimpleNamespace(user_id="u"))
    # The old score was computed on the old JD: kept, but no longer real.
    assert writes == [(40.0, True)]
    assert (out.new_match_score, out.score_is_proxy) == (None, True)


async def _none():
    return None

