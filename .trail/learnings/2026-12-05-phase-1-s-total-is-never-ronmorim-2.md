---
title: "Phase 1's total is never a match score, and the job title no longer reaches the ATS base score"
author: RonMorim
date: 2026-12-05
branch: fix/no-title-proxy-in-ats
id: l-0bbade23
scope: repo
status: active
replaces: l-162d3c27
src: agent
touches:
  - backend/services/ats_match_engine.py
  - backend/services/match_score_service.py
  - docs/research/12-match-score-untangle.md
  - backend/api/routes/jobs.py
---

## Decided
- 2026-12-05, founder's call (F6 in docs/research/12-match-score-untangle.md): `_phase1().total` (score_basis "phase1") is a keyword count on its own 40/35/25 scale, not a match score. In a mocked check, the same job scored about 98 there and 67 on the composite. A title-only JD scored 50-70 there and about 28 under Principle 4.
  - `POST /api/jobs/{id}/fetch-jd` (backend/api/routes/jobs.py) scores with `refresh_user_scores(user_id, only_job_id=…)`, the same path the feed uses, and counts one daily analysis. It marks the old score proxy first, so the job stays proxy if the new scoring fails.
  - `feed_service.force_rescore_all` (s4, and refresh-all) writes only for thin-JD jobs: `finalize_composite(compute_local_proxy_score(title, jd), 0, 0, thin_jd=True)`, kept proxy. Jobs with a real JD are s2's to score.
  - `MatchScorePanel` (CV preview) shows keyword coverage, `keyword_overlap / 40`, under "key terms found in this CV". It never shows `total`, and it never compares against the feed score ("boosted from").
- 2026-12-05 (F3): `_llm_dual_score` raises `MatchScoreUnavailable` instead of returning 60/60. Callers treat the raise as "not scored". `score_basis` names the formula behind every total.
- 2026-12-05 (F2, option a): `compute_ats_match` (backend/services/ats_match_engine.py) has no title term. `base_score = 12/17 × competency + 5/17 × impact`, which keeps the old 60:25 ratio. Until now `W_LOCAL = 0.15` took `compute_local_proxy_score`, a set of fixed PM/CS title tiers that never read the profile. With `score_basis == "ats_fallback"` that made the title about 6% of the total, which went against the 2026-11-17 decision.
  - Mocked check: one JD and CV scored 48.1 as "Senior Product Manager" and 45.9 as "Senior Backend Engineer". Both now score 42.9. Structural-path totals are unchanged.
  - Option (b), dropping the `ats_base` fallback in `finalize_composite`, was not taken. It would push every structural failure onto LLM-only scoring.

## Watch out
- Anything new that writes `user_job_matches.match_score` with `is_proxy=False` must take the score from the full composite (`compute_match_score_async(run_llm_validation=True)`, or `refresh_user_scores`), never from `run_llm_validation=False`.
- `compute_local_proxy_score` now feeds only the thin-JD composite and the displayed `local_score`. Do not pass it into any new scoring layer (Principle 5). `backend/tests/test_ats_ignores_job_title.py` guards the ATS path.
- A new caller of `compute_match_score_async(run_llm_validation=True)` must catch `MatchScoreUnavailable`.
