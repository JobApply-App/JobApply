---
title: "Weak tailored CVs start at upload: extraction keeps 1-2 sentences per role, not the original bullets"
author: RonMorim
date: 2026-11-29
branch: fix/cv-writing
cost: { minutes: 5, tokens: 71534 }
id: l-907a77ff
scope: repo
status: active
src: agent
touches:
  - backend/agents/tailor.py
  - backend/models/cv.py
  - backend/services/cv_localize.py
  - docs/research/08-cv-writing-guidelines.md
  - docs/research/09-companies-and-costs.md
  - backend/api/routes/profile.py
  - backend/repositories/company_repository.py
  - backend/services/industry_groups.py
  - backend/services/match_score_service.py
  - backend/tests/test_company_preferences.py
---

## Decided
The root cause of "correct but unconvincing" CVs is upstream of the writer prompt. `cv_aggregator_service.py` extraction schema stores each role as a "1-2 sentence description" (`experiences[].summary`), and no original CV text is kept (`cv_documents` has only id/user_id/summary/uploaded_at). `user_profile._merged_experience` turns that into a single bullet, so `build_full_text` gives the tailor ~one sentence per role.

Measured 2026-11-29 in production (aggregate, read-only): CV-sourced roles median 146 chars, 1 item, 23% contain any digit; Ariel-sourced roles median 248 chars, 48% with a digit. A real CV carries ~4 bullets x ~100 chars per role. Analysis in docs/research/11-cv-writer-gap-analysis.md.

## Tried and ruled out
Fixing quality through the writer prompt alone: it cannot write 3-4 strong, honest bullets from one sentence; it pads (generic) or adds unsupported detail.

## Watch out
The benchmark people (docs/research/benchmark/people/*.yaml) have 3-5 rich bullets per role, far richer than real uploads, so benchmark CV quality overstates what users get. Also tailor.py contradicts itself on allocation (Step B relevance vs line ~551 "most recent role carries the most bullets"), and the code caps entry 0 at 4 bullets and the rest at 3.
