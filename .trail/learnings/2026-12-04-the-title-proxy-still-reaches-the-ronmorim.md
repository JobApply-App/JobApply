---
title: "The title proxy still reaches the match score through the ATS base score, and feed_service's rebuild branch never runs"
author: RonMorim
date: 2026-12-04
branch: fix/cv-writing
cost: { minutes: 3, tokens: 87893 }
id: l-e343c39f
scope: repo
status: active
src: agent
touches:
  - docs/research/12-match-score-untangle.md
  - backend/services/match_score_service.py
---

## Decided
Nothing changed yet. Analysis only, written up in docs/research/12-match-score-untangle.md (2026-12-04). Ron decides on the fixes that change scores.

## Watch out
- `compute_match_score_async` (backend/services/match_score_service.py) computes `compute_local_proxy_score` on the full path too, and passes it to `_run_ats_engine`. In ats_match_engine.py it enters `base_score` at `W_LOCAL = 0.15`. When `_compute_structural` returns None, `finalize_composite` falls back to `ats_base`, so the profile-blind title heuristic still gets about 6% of the score. This contradicts the 2026-11-17 decision that it has no weight once the LLM has read the JD.
- The rebuild branch in `feed_service._enrich_one` (`if local_stored is not None and result.local_score == 0.0`) never runs: the local proxy's floor is 20.8. If it did run, it does not pass `structural`, and the score would silently revert to the ats_base formula.
- `_run_ats_engine` always uses `heuristic_structured_jd` and ignores `jd_structured`, while `_jd_requirements` (the structural dimensions) prefers `jd_structured`. So `ats_gaps`/knockout and `missing_must_haves` can disagree for the same job.
- `_find_prior_employer` has a second copy in match_dimensions.py ("mirrors exactly"). It runs 4 times per score. A change to the Principle 2 matching rule must touch both copies.
- `MatchScoreResult.as_dict()` omits `proximity_delta`, even though `total` includes it.
