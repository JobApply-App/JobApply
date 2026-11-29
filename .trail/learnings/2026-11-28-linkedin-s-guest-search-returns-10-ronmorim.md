---
title: "LinkedIn's guest search returns 10 cards per request; the scraper stepped by 25 and lost 60% of jobs"
author: RonMorim
date: 2026-11-28
branch: feat/linkedin-fill-new
id: l-f606991a
scope: repo
status: active
src: agent
touches:
  - ".github/workflows/linkedin_scraper.yml"
  - backend/repositories/linkedin_job_repository.py
  - backend/scripts/linkedin_israel_jobs.py
---

## Decided
`backend/scripts/linkedin_israel_jobs.py` advances `start` by the number of cards a request actually returned, not by a fixed 25. With `--target-new N` it skips cards whose LinkedIn id is already in `linkedin.jobs` (`linkedin_job_repository.existing_linkedin_job_ids`, a single SELECT) and keeps paging until it has N new ones, so each run goes deeper than the last. The workflow now runs `--hours 168 --target-new 200 --max-pages 100` twice a day (Ron's call, 2026-11-28: "pull 200 we don't have yet each run until we have everything").

## Tried and ruled out
Measured on 2026-11-28: start=0, 10, 20 and 25 each returned 10 cards with no overlap, so stepping by 25 skipped 15 of every 25. The 12h window ran out by start=200 (roughly 100–200 jobs in all of Israel), and with the skipping each run saved only about 40 of them. The 7-day window still served 10 cards at start=990.

## Watch out
- The guest search stops at start≈1000, so a single query sees at most about 1000 jobs. Going past that needs the query split, for example by keyword or city.
- 429s are frequent even at 2 s between requests; pages that keep failing are skipped after 3 tries.
- `existing_linkedin_job_ids` raises on a DB error rather than returning an empty set. An empty set would silently make every card "new" again.
