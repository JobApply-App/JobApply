---
title: A scorer model with no valid answer raises MatchScoreUnavailable; the title proxy still reaches the ATS base score
author: RonMorim
date: 2026-12-05
branch: fix/match-score-honest-failure
id: l-2e18ec25
scope: repo
status: active
replaces: l-f54113d2
src: agent
touches:
  - backend/services/feed_service.py
  - backend/services/match_score_service.py
  - backend/tests/test_same_input_same_score.py
  - docs/research/12-match-score-untangle.md
  - docs/research/benchmark/run_benchmark.py
---

## Decided
- 2026-12-05, founder's call (F3 in docs/research/12-match-score-untangle.md): `_llm_dual_score` raises `MatchScoreUnavailable` on a missing key, a provider error, or an unparseable or invalid answer. It used to return 60/60 with `llm_validated=True`, which looked like a real score. `compute_match_score_async` lets the exception propagate. Callers already turn an exception into "not scored": `feed_service._enrich_one` and `discovery._enrich_job` leave the stored score as it was, and count a failure only when providers are up. `analyze_job` answers 422 `analysis_failed`, and `/match-score` answers 502 `ai_failed`. The frontend already explains both codes.
- The regex repair in `_parse_json_robust` needs both scores. It no longer fills a missing score with 60.
- `MatchScoreResult.score_basis` names the formula behind `total`: structural / ats_fallback / llm_only / thin_jd / phase1. It is also stored in the score history row.
- 2026-12-04 (F1): `_jd_requirements` runs once per score, and the ATS engine gets the same must-haves as `_compute_structural`. There is one prior-employer rule, `match_dimensions._find_prior_employer`.

## Watch out
- The full path passes `compute_local_proxy_score` to `_run_ats_engine`, where it is `W_LOCAL = 0.15` of `base_score`. With `score_basis == "ats_fallback"`, the profile-blind title heuristic is about 6% of the score. This is against the 2026-11-17 decision that it has no weight once the LLM has read the JD.
- A `score_basis == "phase1"` total (tailor, copilot) is on Phase 1's own 40/35/25 scale. In a mocked check, the same job scored about 98 there against 67 on the composite.
- A new caller of `compute_match_score_async(run_llm_validation=True)` must catch `MatchScoreUnavailable`, or a provider outage becomes a crash.
