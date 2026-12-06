---
title: "A long joint company name breaks between its organisations, beside its role"
author: RonMorim
date: 2026-12-06
branch: fix/long-company-flows
id: l-a411f9b0
scope: repo
status: active
src: agent
touches:
  - backend/services/pdf_builder.py
  - backend/tests/test_cv_hebrew_docx.py
---

## Decided
In the PDF fit script (`_FIT_SCRIPT` in backend/services/pdf_builder.py), a company that still wraps after fitting is first split at separators that join organisations (" x ", "×", " / ", " | ", " + ") into no-wrap parts, so it starts beside its role like every other company: "Marketing & Product Design Intern | Microsoft x Reichman University x" / "Tel Aviv Museum of Art". Only when that fails does it go on its own line, without the role's bar (#264). Both are undone if the re-measured page no longer fits.

## Tried and ruled out
- Every experience company on its own line, to keep them all alike: on Ron's Cloudinary CV this cost 4-5 bullets in every template (midnight 10 -> 6, ats_clean 11 -> 8).
- Letting the company wrap like plain text: it broke inside a name ("Tel Aviv / Museum of Art").
- Splitting at " - ", "&" or ",": the dash is part of one name in "Solution - Insurance and Financial Agency" and "IDF - Signal Corps", and "Solution -" alone at a line end read as broken.
- Tightening letter spacing: the Microsoft line was 41px short of 590px, far too much to hide.

## Watch out
`_FIT_SCRIPT` is a normal Python string: a JS regex needs `\\s`, not `\s`.
