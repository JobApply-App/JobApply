---
title: "Which ATS the big Israeli employers use: Eightfold, SmartRecruiters, own sites, or bot walls (247/403)"
author: RonMorim
date: 2026-11-28
branch: feat/ashby-hibob
id: l-2fee9d95
scope: repo
status: active
src: agent
touches:
  - backend/main.py
  - backend/scrapers/ats_board_adapters.py
  - backend/scrapers/ats_detect.py
  - backend/scrapers/scraper_manager.py
---

## Decided
Ashby (`AshbyBoardAdapter`) and HiBob (`HiBobBoardAdapter`) were added to `backend/scrapers/ats_board_adapters.py`. HiBob has no documented public API. Its career SPA reads every job from `GET https://{company}.careers.hibob.com/api/job-ad` with the header `companyidentifier: {company}`, and job pages live at `/jobs/{id}`. This was found in its front-end bundle, not in any docs, so it can change without notice.
On Ashby, `workplaceType == "Remote"` marks a remote job. `isRemote` is set on hybrid jobs too (Verint's hybrid Bengaluru jobs have it).
Verint (Ashby, slug `verint`) and Snyk had no job in Israel on 2026-11-28, so they are not defaults. The link on Verint's careers page, `jobs.ashbyhq.com/{uuid}`, 404s, so `ats_detect` ignores UUID-shaped Ashby slugs.

## Tried and ruled out
A probe of the large employers on 2026-11-28, one GET each:
- Microsoft, Teva and Amdocs are on Eightfold. `GET {host}/api/pcsx/search?domain=microsoft.com&location=Israel` answers JSON for Microsoft (25 in Israel). Teva's `/api/apply/v2/jobs?domain=tevapharm.com` returned 33. `/api/apply/v2` returns 403 "Not authorized for PCSX" on Microsoft and Amdocs.
- Check Point is on SmartRecruiters (`api.smartrecruiters.com/v1/companies/CheckPointSoftwareTechnologies2/postings?country=il`, 39 jobs).
- Amazon has its own JSON at `amazon.jobs/en/search.json?normalized_country_code[]=ISR` (164). `loc_query=Israel` is ignored and returns 10000 hits.
- IAI (jobs.iai.co.il) and Rafael answer status 247, and elbitsystems.com answers 403. Those are bot walls, which we do not get around. elbitsystemscareer.com is a custom Next.js site with no ATS behind it.
- Google, Apple and Meta have their own JS-rendered systems with no public list API.

## Watch out
None of Eightfold, SmartRecruiters or Amazon is built yet. Each needs its own adapter. The defense companies (IAI, Rafael, Elbit) are the changedetection pilot's question, not an adapter's.
