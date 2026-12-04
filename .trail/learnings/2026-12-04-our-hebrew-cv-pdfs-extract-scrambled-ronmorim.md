---
title: Our Hebrew CV PDFs extract scrambled; DOCX extracts exactly
author: RonMorim
date: 2026-12-04
branch: fix/cv-rulebook
id: l-fd61af31
scope: repo
status: active
src: agent
touches:
  - backend/services/pdf_builder.py
  - backend/templates/cv/ats_clean.html
  - backend/templates/cv/diagonal.html
  - backend/templates/cv/espresso.html
  - backend/templates/cv/midnight.html
  - backend/templates/cv/mint.html
  - backend/templates/cv/sage.html
---

## Decided
- Ron's rule (2026-12-04): CV body text 10-11pt, one scale factor for header and body, headings <=14pt, name <=22pt, nothing under 9.5pt; a long CV loses old bullets instead of shrinking. Implemented in `_FIT_SCRIPT` (backend/services/pdf_builder.py) and tested in backend/tests/test_cv_typography.py.
- Text keeps >=1.27 cm from every page edge in every template.

## Tried and ruled out
- Measuring font size with `round(size, 1) < 10` called 10pt text "under 10": Chromium writes 9.99. Compare with a tolerance (>= 9.99).
- Driving Microsoft Word with osascript to export a DOCX as PDF hangs at a dialog (file access from /private/tmp); it left Word open on Ron's screen. Do not script Word; ask Ron to export the file.

## Watch out
- RTL test (docs/research/12-cv-rulebook-review.md): Chromium Hebrew PDFs keep 0-3 of 27 Hebrew lines intact in PyMuPDF/pdfminer/pdfplumber, and date ranges come out reversed ("2021 - 2019"). DOCX keeps all of them. `ats_text_issues` only checks name/email/phone, so it does not catch this.
