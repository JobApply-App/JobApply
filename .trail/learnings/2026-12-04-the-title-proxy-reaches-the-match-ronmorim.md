---
title: The title proxy reaches the match score through the ATS base score when the structural pass fails
author: RonMorim
date: 2026-12-04
branch: refactor/match-score-untangle
id: l-f54113d2
scope: repo
status: active
replaces: l-e343c39f
src: agent
touches:
  - backend/services/feed_service.py
  - backend/services/match_dimensions.py
  - backend/services/match_score_service.py
  - backend/tests/test_proximity.py
---

## Decided
2026-12-04 (docs/research/12-match-score-untangle.md), with no score change:
- One JD requirement list per score: `_jd_requirements` runs once in `compute_match_score_async`, and the ATS engine and `_compute_structural` both get its `must_haves`/`nice_haves`. So with `jd_structured` present, `ats_gaps` lists the structured lines, the same ones as `missing_must_haves`.
- One prior-employer rule: `match_dimensions._find_prior_employer`. `match_score_service._find_prior_employer(cv_data, …)` delegates to it.
- `MatchScoreResult` is built with `dataclasses.replace(p1, ...)`, and `as_dict()` is `asdict(self)`, so no field can be left out of the payload.
- Removed: sync `compute_match_score`, the Confidence Matrix path in `_phase1`, and feed_service's local_stored rebuild branch (it could never run, because the local proxy's floor is 20.8).

## Watch out
- The full path passes `compute_local_proxy_score` to `_run_ats_engine`, where it is `W_LOCAL = 0.15` of `base_score`. When `_compute_structural` returns None, `finalize_composite` falls back to `ats_base`, so the profile-blind title heuristic gets about 6% of the score. This is against the 2026-11-17 decision that it has no weight once the LLM has read the JD.
- The `run_llm_validation=False` total (tailor, copilot) is Phase 1's own 40/35/25 scale. In a mocked check, the same job scored about 98 there against a composite of 67.
- The LLM fallback is 60/60 with `llm_validated=True`, so a failed call looks like a real score outside the feed.
