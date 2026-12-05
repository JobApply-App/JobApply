---
title: "Phase 1's total is never stored or shown as a match score; the title proxy still reaches the ATS base score"
author: RonMorim
date: 2026-12-05
branch: fix/phase1-score-not-a-match-score
id: l-162d3c27
scope: repo
status: active
replaces: l-2e18ec25
src: agent
touches:
  - backend/api/routes/agents.py
  - backend/api/routes/jobs.py
  - backend/services/feed_service.py
  - docs/research/12-match-score-untangle.md
  - frontend/next-env.d.ts
  - frontend/src/components/MatchScorePanel.tsx
  - frontend/src/locales/en.ts
  - frontend/src/locales/he.ts
  - frontend/src/locales/types.ts
---

## Decided
- 2026-12-05, founder's call (F6 in docs/research/12-match-score-untangle.md): `_phase1().total` (score_basis "phase1") is a keyword count on its own 40/35/25 scale, not a match score. In a mocked check, the same job scored about 98 there against 67 on the composite, and a title-only JD scored 50-70 against Principle 4's ~28.
  - `POST /api/jobs/{id}/fetch-jd` (backend/api/routes/jobs.py) scores with `refresh_user_scores(user_id, only_job_id=…)`, the same path the feed uses. It counts one daily analysis. It marks the old score proxy first, and the job stays proxy if the new scoring fails.
  - `feed_service.force_rescore_all` (s4, and refresh-all) writes only for thin-JD jobs: `finalize_composite(compute_local_proxy_score(title, jd), 0, 0, thin_jd=True)`, kept proxy. Jobs with a real JD are s2's to score.
  - `MatchScorePanel` (CV preview) shows keyword coverage, `keyword_overlap / 40`, under "key terms found in this CV". It never shows `total` or a "boosted from" comparison with the feed score.
- 2026-12-05 (F3): `_llm_dual_score` raises `MatchScoreUnavailable` instead of returning 60/60, and callers treat the raise as "not scored". `score_basis` names the formula behind every total.

## Watch out
- Anything new that writes `user_job_matches.match_score` with `is_proxy=False` must take it from the full composite (`compute_match_score_async(run_llm_validation=True)`, or `refresh_user_scores`), never from `run_llm_validation=False`.
- The full path passes `compute_local_proxy_score` to `_run_ats_engine`, where it is `W_LOCAL = 0.15` of `base_score`. With `score_basis == "ats_fallback"`, the profile-blind title heuristic is about 6% of the score. This is against the 2026-11-17 decision.
- A new caller of `compute_match_score_async(run_llm_validation=True)` must catch `MatchScoreUnavailable`.
