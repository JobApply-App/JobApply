---
title: "CV writer rules changed by the founder on 2026-12-03: relevant numbers only, 12 bullets, military per case, no SaaS persona"
author: RonMorim
date: 2026-12-03
branch: fix/cv-writer-prompt
id: l-f9419e21
scope: repo
status: active
src: agent
touches:
  - backend/agents/tailor.py
---

## Decided
Ron chose these from the second CV research report for `backend/agents/tailor.py`: 5-8 must-haves plus the exact job title instead of a 20-term table; only numbers that measure a result or a relevant scope (this narrows "real numbers must be kept" in l-bb1ec750: a stated result still stays, an irrelevant count may go); ordinary verbs allowed, five stock verbs at most once; no minimum bullet length; at most 12 bullets; persona follows the job's sector; military one line by default, omitted only for a job abroad or a long career with no room. Next after this: a step that asks the user about the 2-3 weakest bullets, then native Hebrew writing.
## Tried and ruled out
Worked examples from "an unrelated domain": a warehouse candidate's CV took the example's method ("scan verification"), so the prompt now bans the methods as well as the numbers.
## Watch out
A rule can be removed from `_SYSTEM_PROMPT` and live on in the user message: "keyword coverage (>=16/20 required)" did from 2026-11-20 to 2026-12-03. With a Hebrew job ad and cv_locale "en" Claude sometimes writes Hebrew, because `_output_language_directive("en")` is empty.
