---
title: "CV bullets are one line or two full lines, never a word over; the Word file is measured with Word's hidden 1.15 spacing"
author: RonMorim
date: 2026-12-05
branch: fix/docx-fit-and-content
id: l-560f4400
scope: repo
status: active
src: agent
touches:
  - backend/agents/gatekeeper.py
  - backend/agents/tailor.py
  - backend/models/cv.py
  - backend/services/docx_builder.py
  - backend/tests/test_cv_education_and_orphans.py
  - backend/tests/test_cv_writer_relevance.py
---

## Decided
- Bullet length (Ron, 2026-12-05): no hard one-line rule, because it can cut the message. A bullet is one printed line (up to 95 characters) or two full lines (160-200), never 96-159, which leaves a word or two alone on the second line. LIMITS["exp_bullet"] is 200. Rule lives in the writer prompt, STEP 5, the schema text, the refine prompt and gatekeeper (backend/agents/tailor.py, gatekeeper.py, models/cv.py, .claude/skills/cv-writing/SKILL.md).
- No "Completed"/"Graduated" under a degree or course: every degree on a CV was finished (models/cv.education_note, applied in tailor, pdf_builder, docx_builder).
- Employer names keep the profile's spelling when they differ only by case, "&"/"and" or punctuation (tailor._restore_company_names). Titles may still be translated (the Nov 20 honesty learning); this touches companies only.
- The Word file is fitted to one page in docx_builder: 10.5pt/2cm, then 1.5cm, 10pt, 1.27cm, single spacing, then the oldest roles' last bullets, as the PDF does.

## Tried and ruled out
- Tightening PDF bullet spacing to -0.16em word spacing to pull a lone word back: extraction stayed clean but on screen words looked glued ("BuiltMonday.comworkflows"). Capped at -0.05em; the rest get text-wrap: pretty.

## Watch out
- python-docx's default template sets 1.15 line spacing in docDefaults (w:line="276"). A single Arial line is already 1.15 of the font size, so a line takes ~1.32 of it. Measuring with 1.15 called a 113% page 98%. docx_builder now sets the spacing on Normal explicitly and measures with both factors.
- Helvetica (PyMuPDF's built-in "helv"/"hebo") has Arial's metrics, so no font file is needed to measure Arial text on the server; Hebrew needs Arial or Liberation Sans, else an estimate.
