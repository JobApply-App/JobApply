---
title: "Big Israeli employers: SmartRecruiters and Eightfold have adapters; bot-walled or own-site companies come from a LinkedIn company search"
author: RonMorim
date: 2026-11-28
branch: feat/ashby-hibob
id: l-1d38b091
scope: repo
status: active
replaces: l-2fee9d95
src: agent
touches:
  - backend/main.py
  - backend/scrapers/ats_detect.py
  - backend/scrapers/scraper_manager.py
  - ".github/workflows/linkedin_scraper.yml"
---

## Decided
Adapters (backend/scrapers/):
- `ats_board_adapters.py`: Ashby, and HiBob. HiBob has no documented API. Its career SPA calls `GET {co}.careers.hibob.com/api/job-ad` with the header `companyidentifier: {co}`, and job pages are `/jobs/{id}`.
- `smartrecruiters_adapter.py`: Check Point (`CheckPointSoftwareTechnologies2`), with `country=il` filtered server-side and one detail call per posting for the JD.
- `eightfold_adapter.py`: Microsoft, Teva, Amdocs, PayPal. company_url is `https://{host}/careers?domain={d}`. The PCSX API is tried first, then `/api/apply/v2`; each tenant answers only one of them (Teva answers v2, the others PCSX). `ats_detect.detect_eightfold` reads the domain from the page's `"domain": "..."` config.
- SmartRecruiters and Eightfold are Israel only, like Workday, because their lists are filtered server-side. When only metadata came back, the JD is None rather than a title-only "JD".

Companies with no usable API (IAI and Rafael answer 247; Elbit's site and Google, Apple, Meta, Cellebrite, monday.com, Wix and Playtika are their own systems) are covered by a second step in `.github/workflows/linkedin_scraper.yml`. It runs a LinkedIn guest search with `--keywords "<company>"`, one page, last 24h. The general run only takes the newest jobs in all of Israel, so in two runs it caught Elbit 3 times and IAI and Rafael never. A company-name search returned about 10 of that company's own jobs each.

## Tried and ruled out
- On Ashby, `isRemote` is set on hybrid jobs too, so `workplaceType == "Remote"` is used instead.
- Verint's careers page links `jobs.ashbyhq.com/{uuid}`, which 404s; its board is `verint`. Verint and Snyk had no job in Israel, so they are not defaults.
- `/api/apply/v2` returns 403 "Not authorized for PCSX" on PCSX tenants.
- Amazon's `loc_query=Israel` is ignored; `normalized_country_code[]=ISR` works (164 jobs). No adapter yet.

## Watch out
- The HiBob and Eightfold endpoints are what those companies' own front ends call, not published APIs, so they can change without notice.
- The LinkedIn keyword search also matches other companies' text (Playtika's search returned a SciPlay job and a Playtech job). The upsert keeps them, since they are real Israeli jobs.
