---
title: The CV writer cannot hold a character-count rule; bullet length is counted in code
author: RonMorim
date: 2026-12-05
branch: fix/docx-compat-and-fit
id: l-adad87bc
scope: repo
status: active
src: agent
touches:
  - backend/agents/tailor.py
  - backend/services/docx_builder.py
  - backend/services/pdf_builder.py
  - backend/tests/test_cv_education_and_orphans.py
  - backend/tests/test_cv_hebrew_docx.py
---

## Decided
- The prompt rule "a bullet is one line (<=95 chars) or two full lines (160-200), never 96-159" (tailor.py) is not followed by the model: Ron's two CVs of 2026-12-05 had all 15 bullets at 104-153 characters. Each left a few words alone on a second line, the page filled with half-empty lines, and the fitters dropped bullets from older roles (11 written, 4 cut from the Word file, 6 from the PDF).
- `_fix_bullet_lengths()` in backend/agents/tailor.py counts in code and sends only the bullets in the gap to one short call (claude-haiku-4-5 via call_llm). A rewrite is kept only if it lands in range and adds no number missing from the bullet or the profile. It runs before the grounding gate, so expansions are still verified.
- Company line (Ron, 2026-12-05): if one entry's organisation drops to the next line, every entry of that section moves its organisation to its own line. In the PDF this is done in `_FIT_SCRIPT`, which then fits the page again. In the DOCX, `_Writer.fits_one_line` decides it, and the organisation goes on the dates line.

## Watch out
- 95 characters is one line in the full-width templates and the Word file, about 100 at 10pt. In the side-column templates (sage, mint, espresso, diagonal) a line holds about 60, so one-line bullets still wrap there.
- The blank strip under the last section of a PDF is usually the template's bottom padding, not wasted space. Check `.body`'s bounding box before "fixing" it.
