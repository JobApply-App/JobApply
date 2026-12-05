---
title: The CV writer cannot hold a character-count rule; bullet length is counted in code
author: RonMorim
date: 2026-12-05
branch: fix/own-line-costs-bullets
id: l-1235c31b
scope: repo
status: active
replaces: l-adad87bc
src: agent
touches:
  - backend/services/docx_builder.py
  - backend/services/pdf_builder.py
  - backend/tests/test_cv_typography.py
  - backend/agents/tailor.py
---

## Decided
- The prompt rule in tailor.py says a bullet is one line (up to 95 characters) or two full lines (160-200), never 96-159. The model doesn't follow it. Ron's CVs of 2026-12-05 had all 15 bullets at 104-153 characters. `_fix_bullet_lengths()` in backend/agents/tailor.py counts in code and sends only the bullets in that gap to one short call. It runs before the grounding gate. On Ron's next CV (Cloudinary) it fixed 12 of 12.
- When a page is too long, bullets are cut in this order, the same in `_FIT_SCRIPT` (pdf_builder.py) and `_cut_one` (docx_builder.py):
  1. Older roles, oldest first, down to one bullet each.
  2. Service bullets.
  3. The latest role, down to three, then down to one.
  The old order cut the latest role before the service bullets. Ron's Cloudinary PDF kept only one bullet of his current job.
- Company on its own line (Ron, 2026-12-05). If one entry's organisation drops to the next line, every entry's organisation goes on its own line, but only when the page still fits at 10pt with no bullet cut. Otherwise the layout stays as it was.
  - Word puts the company on the dates line, which adds no lines, so it always aligns them.

## Tried and ruled out
- Moving every company to its own line unconditionally (#262). It adds a line per role, and on Ron's Cloudinary CV it cost 2-5 bullets per template and pushed espresso and diagonal below 10pt. My test only checked one CV and never compared the number of cuts with and without the change.
- Shortening "Tel Aviv Museum of Art" to "Tel Aviv Museum" doesn't stop the wrap in midnight.

## Watch out
- 95 characters is one line in full-width templates and in Word. In the side-column templates (sage, mint, espresso, diagonal) a line holds about 60 characters, so those still cut 3-6 bullets on a full CV.
- Before changing layout, compare `data-fit-cut` for the same CV before and after the change, in all 6 templates.
