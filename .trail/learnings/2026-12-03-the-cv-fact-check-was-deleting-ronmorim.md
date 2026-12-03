---
title: "The CV fact check was deleting true bullets: unparsed repairs, '5 months' read as 5m, and 7M vs 7 million"
author: RonMorim
date: 2026-12-03
branch: fix/cv-fact-check
id: l-5270dec7
scope: repo
status: active
src: agent
touches:
  - backend/services/cv_grounding.py
  - backend/services/cv_assembly_engine.py
---

## Decided
`backend/services/cv_grounding.py` repairs or removes bullets whose numbers and names are not in the profile. On 2026-12-03 generated CVs for the invented benchmark people lost true, strong bullets. Causes fixed: Claude adds prose after the JSON, so no rewrite was ever read and every flagged bullet was deleted; "5 months" matched as "5m"; "2021." differed from "2021"; "7M" differed from "7 million"; profile words in another case and acronyms of profile phrases (NRR) were unknown.
## Tried and ruled out
Fixing only the JSON parsing: Hebrew bullets were still deleted, because the rewrites were flagged for the same spelling differences.
## Watch out
`backend/services/cv_assembly_engine.py` has its own copy of the old number regex (Ariel's single-bullet edits) and was not changed. The initials rule accepts any 3-4 word run, so a short acronym can pass by chance.
