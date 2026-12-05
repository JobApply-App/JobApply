---
name: cv-writing
description: How to write a tailored 1-page CV for a specific job in this project (English or Hebrew). Use when writing or reviewing a CV by hand, changing the CV writer/tailor prompts (backend/agents/tailor.py, resume agent), judging generated CV output, or deciding bullets per role, what to cut, the summary, or skills. Encodes the content craft researched in docs/research/10-cv-content-craft.md.
---

# Writing a tailored CV

The bar is Ron's: **would he upload this and submit it to the job?** A CV that is correct and fits the page but says nothing specific to this job fails.

The core insight: a tailored CV is a **selection** problem before it is a writing problem. The reader's question is "has this person done *this* job?". The first pass (seconds) answers it from role header lines alone: title, company, dates. The second pass (minutes) checks whether the bullets prove it. Allocating bullets by recency answers a different question ("what did they do lately?"), which is why such CVs read as average.

Full rules with sources and evidence grades: `docs/research/10-cv-content-craft.md` (R1–R35). Honesty, anti-AI-voice and layout rules: `docs/research/08-cv-writing-guidelines.md` and `06-cv-generation.md`. This file is the working procedure.

## Hard limits (never break)

- **No invention.** Every fact, number, tool and title comes from the user's profile or source CV. Never estimate a figure. If a strong bullet needs a number that isn't there, flag it as a question for the user ("How many accounts? From what baseline?").
- **Real titles, real dates.** A headline may name the target role; experience entries keep the real title.
- **Never penalise** a career pivot or overqualification (CLAUDE.md principle 3). Reframe by choosing true facts; never hide seniority by changing a title.
- **One page.** About 8–12 bullets in total, only as many as fit the page. An English bullet is one printed line (up to 95 characters) or two full lines (160–200), never in between: 96–159 leaves a word or two alone on the second line, so cut it to one line or, when the message needs it, complete the second line with context, method or result from the profile. Most bullets are one line; no minimum (equal lengths read as AI). One printed line holds about 100 (Sage about 70). For Hebrew, measure rendered lines; don't assume the English figure. (Ron, 2026-12-05: no hard one-line rule, it can cut the message.)

## Procedure

### 1. Read the JD for its argument
- List its top 3–5 **must-have requirements**, in the JD's own words.
- Choose **2–3 themes**: the things this CV must prove (for example "B2B customer onboarding at scale", "data-driven retention").
- Pick the language. An English JD at a tech or global firm gets English. A Hebrew JD, or a local, public or non-tech employer, gets Hebrew. The English must be written natively; never translate the Hebrew line by line.

### 2. Score every role for relevance to this JD
Score each role (and military/national service, which counts as a role) 0–3:
- **3** = did this kind of job
- **2** = substantial overlapping work
- **1** = transferable only
- **0** = unrelated

Recency only breaks ties.

### 3. Allocate the bullet budget by relevance

| Tier | Bullets |
|---|---|
| Top role (highest score, whatever its date) | 3–4; 5–6 when it is clearly the most relevant; up to 8 when it is the only job |
| Other relevant roles | 2–3, each proving a *different* theme |
| Low-relevance recent/current role | 1–2: its single most transferable proof, not its core duty |
| Low-relevance older role | 0–1 (the header line alone is fine) |
| Older than ~15 years or shorter than ~6 months, and irrelevant | One "Earlier experience" line, or omit if that leaves no visible gap |

Rules for laying out roles:
- Every role shown keeps its header line, even with 0 bullets.
- Display order stays reverse-chronological.
- If the latest role scores low and an older one high, consider splitting experience into "Relevant Experience" and "Additional Experience".
- Show a promotion chain as one role block with stacked titles and one budget.
- Group contract or freelance work under one heading.

### 4. Choose the facts, then write
For each role, pick the facts that prove the themes:
- Order bullets by JD relevance. The first bullet of the top role proves the JD's #1 requirement.
- Every bullet = **verb + object/scope + result** (Bock's XYZ is a checklist of parts, not a sentence template). Give a baseline when the source has one ("from 50 to 100").
- **Duty test:** if the bullet could appear in that role's job ad, it's a duty. Rewrite it with its result, or drop it.
- No outcome number? Fall back in this order: a scope fact that is present (team size, accounts, users, budget, volume), then a qualitative outcome that is present (first, recognition, before/after), then verb + scope + purpose.
- **Mirror the JD honestly.** Use the JD's term only when it names the same real activity. Never import a tool or skill the profile lacks. Use a key term about 2–3 times in the whole CV, keep the same term for a theme throughout, and put the keyword in the first 3–5 words of the bullet.
- English: a varied action verb, past tense for past roles, present tense for the current one, no pronouns.
- Hebrew: action nouns ("ניהול צוות של 6", "הובלת…"), no first person, formal register, tool names in Latin script. Action nouns also avoid grammatical gender. Titles still need the user's form (מנהל/מנהלת).
- An older, junior role still reads at the candidate's current level: pick its most senior true fact.
- If a line runs too long, cut the "by doing Z" clause before cutting the result.
- **Breadth:** up to 2 bullets in the CV may prove no theme when each shows a different, true capability the employer would value. They show the candidate is more than the themes (Ron, 2026-11-30). Anything else that proves nothing is cut.

### 5. Summary: only if it earns its space
- Write one only when the target title differs from the latest title, when the career needs a through-line, or when experience is thin. Otherwise use a one-line headline or nothing.
- Length: 2–3 sentences, no "I". Content: the target-role noun phrase, at least one true proof point, and the themes.
- **Stranger test:** if it could be pasted onto a stranger's CV unchanged, delete it. Never write an objective. Leave "N years of experience" out of senior summaries.

### 6. Skills
- About 9–12 hard skills or tools in 2–3 labelled groups. JD matches come first, in the JD's wording, and only if they are in the profile.
- Each of the top 3 skills should also appear as evidence in a bullet.
- Soft skills go into bullets as evidence, never into the list.
- Drop skills implied by others, office basics and generic traits. Keep a certification only if the JD names it.

### 7. Cut to fit
Cut in this order:
1. hobbies;
2. GPA and coursework (after ~3 years of experience; education also moves below experience, as degree, institution and year);
3. irrelevant extras (volunteering or certifications the JD doesn't value);
4. bullets on low-relevance older roles;
5. merging early roles into "Earlier experience".

Never shrink the font to fit.

### 8. Israel specifics
- **Personal details:** name, phone, professional email, LinkedIn, and optionally a city. Never age, ID number, marital status, children or a photo.
- **Military/national service:** score it like a role.
  - Make it a separate section with 2–3 civilian-language bullets when the candidate is junior or recently discharged, when the unit or role matches the JD, or when it was an officer role with management scope.
  - Otherwise give it one line (years, role, unit if recognisable, rank), or omit it.
  - Never include classified detail.
- **Dates:** Hebrew CVs show years only.
- **Unknown company:** if it isn't well known, add a short line on what it does.
- **Gaps:** name a gap in one brief line rather than hiding it.

## Final review (do this every time)

1. **6-second skim:** reading only the header lines and the first words of each bullet, does it say "has done this job"?
2. **Theme coverage:** is each of the 2–3 themes proved by at least one bullet, with no two bullets proving the same thing?
3. **Duty test and stranger test** pass on every bullet and on the summary.
4. **Source check:** can every number, tool and claim be traced to the profile?
5. **Banned words:** none of motivated, passionate, driven, results-oriented, team player, detail-oriented or "think outside the box", and none of the AI-voice tells in `08-cv-writing-guidelines.md`.
6. **Format and proofreading:** each bullet one line or two full lines (no word or two alone on a line), fits one page, zero typos, consistent formatting. Proofread again after the last edit.
7. **Missing facts:** list the questions for the user that would most improve the CV. A weak CV is more often missing facts with scope than suffering from weak prose.

## Evidence honesty

Only these rest on measured data:
- the reading pattern (titles, companies and dates first);
- typos causing rejection (58–77% in recruiter surveys);
- unemployment gaps cutting callbacks (a field experiment).

The allocation and bullet rules are strong practitioner consensus but have **not** been tested against callback rates. The one-page limit is a product choice. Treat the rules as craft, and judge them by Ron's verdict on real CVs.
