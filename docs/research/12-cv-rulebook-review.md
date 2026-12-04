# 12. The Instinct CV rulebook against our CV writer (2026-12-04)

Ron commissioned a rulebook from Instinct: 102 rules in seven layers, each with
an evidence grade (verified data, expert consensus, myth, no source), built
from seven research rounds on 2026-12-04. It is written as instructions for an
agent writing Ron's own CV, so its "Ron's verified facts" section and the
three track variants (PM / CS / PMO) are not product rules. Everything else
was checked against the code.

## Already met

| Rule | What it says | Where we meet it |
|---|---|---|
| ג15, ב27 | No tables, photos, graphics, skill-level bars | No template has any (`backend/templates/cv/*.html`) |
| ג14 | Contact details in the page body, not a header/footer | `<header>` is an element of the body; `ats_text_issues` checks they extract |
| ד5 | A4 | Every template sets 210 × 297 mm |
| ד2 | Document language set | Chromium writes `/Lang` (`he` / `en`) and a tagged PDF |
| ב1-ב3, ב30 | Action verb first, no "I", no "responsible for", no passive | Writer prompt, PASSIVE VOICE BAN (`backend/agents/tailor.py`) |
| ב28 | Summary 2-3 sentences, no objective | SUMMARY LENGTH in the writer prompt |
| ב20 | Tools stay in English in a Hebrew CV | `cv_localize` KEEP IN ENGLISH |
| ב7 | 3-5 bullets a role | Relevance-weighted budget, 12 in all, up to 6 for the most relevant role |
| ג5 | Never hide a gap | Career breaks are kept, dated (#247) |
| ב29, ה12 | Languages as a plain label with a level | Every CV lists the profile's languages and level (#247) |
| א2, א18 | Do not quote "75% rejected by ATS" or "7.4 seconds" | Neither appears anywhere on the site |

## Changed in this branch (Ron's decisions of 2026-12-04)

**Type size (ג8, ג9).** Body text is now 10pt to 11pt. Header and body scale
by one factor, so the ratio between body, headings, dates and name never
changes. Headings stop at 14pt, the name at 22pt (every template's name is now
20pt, so it reaches 22 when the body reaches 11). Nothing prints under 9.5pt.
Space left after the 11pt cap goes to line height and section spacing, both
capped. A CV too long for 10pt loses the last (least relevant) bullet of its
oldest role, down to one a role, then the service bullets. Only after that
does text shrink below 10pt, and the log says so. Before: body text sat at
10pt (Espresso 9.8) with dates at 9-9.5pt, and a long CV shrank to 8.5pt,
while the six 2026-12-03 samples left 4-8 cm of the page empty.

**Margins (ג10).** Text keeps at least 1.27 cm from every edge in every
template. Before: 0.6-1.06 cm at the top in all six, and 0.6-0.9 cm at the
sides in Sage.

**Company names stay whole (ג15).** A company or institution name moves to
the next line whole rather than breaking inside it, so a parser reads
"Northwind Trading" and not "Northwind / Trading".

Tests: `backend/tests/test_cv_typography.py`.

## Kept as decided before

- **ב16, one Hebrew bullet form.** The rulebook says never to mix first-person
  past and action nouns. Ron kept the adaptive form of research 06 §48: the
  rulebook marks this a dispute between commercial sources with no study.
- **ב8, two-line bullets allowed.** The rulebook grades it verified, but on a
  small study that was not peer reviewed. The one-printed-line rule (#239) stays.

## The RTL test (rulebook layer ז, run 2026-12-04)

Two Hebrew CVs from the benchmark (mixed Hebrew, English and numbers), each
as our Chromium PDF in a one-column (ATS Clean) and a two-column (Sage)
template, and as DOCX with and without an explicit RTL setting. Each was
scored on how many of the CV's own lines come out of the text layer intact.

| Version | Extractor | Lines intact | Hebrew lines intact | Date ranges intact |
|---|---|---|---|---|
| Chromium PDF, one column | PyMuPDF | 23/59, 18/44 | 3/27, 2/20 | 2/8, 1/5 |
| Chromium PDF, one column | pdfminer | 20/59, 14/44 | 0/27, 0/20 | 2/8, 1/5 |
| Chromium PDF, one column | pdfplumber | 20/59, 16/44 | 0/27, 0/20 | 2/8, 1/5 |
| Chromium PDF, two columns | the same three | 11-23 of 44-59 | 0-3 | 1-2 |
| DOCX, RTL set or not | python-docx, raw XML | 59/59, 44/44 | all | all |

- PyMuPDF reverses the word order of a Hebrew line; pdfminer and pdfplumber
  reverse the letters in each word ("תוחוקל" for "לקוחות").
- Date ranges come out reversed ("2021 - 2019" for "2019 - 2021") and run into
  the title with no space ("ראש צוות שימור לקוחותPresent - 2021").
- English PDFs extract correctly. The problem is how Chromium (Skia) writes
  right-to-left runs, already seen in research 02 (where pdftotext, not
  installed this time, read the same PDFs correctly).
- DOCX is exact by construction: Word stores text in logical order.
- **Not tested:** a real ATS (Comeet, Greenhouse), and a PDF exported by Word
  (Word opened but stopped at a dialog when driven by script).

**Reading:** a Hebrew CV downloaded from us as PDF is very likely read
scrambled by any parser that works like these three. Greenhouse, Lever,
Workable and Comeet all accept DOCX (rulebook א9, א10, ד1). Offering DOCX for
Hebrew CVs is the change this test supports; it is a decision for Ron.

## Hebrew CVs: DOCX and no English frame (Ron's decisions, later on 2026-12-04)

**Word download.** Every CV can now be downloaded as DOCX next to the PDF
(`backend/services/docx_builder.py`, `POST /api/resumes/export-docx`). It is
the plain parser-first layout: one column, Arial, 10.5pt body, A4 with 2 cm
margins, real Word bullets, contact in the body. Every Hebrew paragraph is
right to left (`w:bidi`) and aligned right explicitly (`w:jc="right"`): `jc`
is fixed to the page (ISO 29500), and with no alignment set Apple's Quick
Look put Hebrew paragraphs on the left. Run with the two benchmark Hebrew
CVs, the DOCX extracted all 27 and 20 Hebrew lines and every date range
intact. Not yet checked in Word itself.

**No English frame on a Hebrew CV.** Ron's review: the samples read left to
right because their first lines were English. Now, on a Hebrew CV:
- the name is the one the user wrote in Hebrew (`personal.name_he`). It is
  asked once, before the first Hebrew CV, with a suggested spelling to
  confirm, and can be edited on the Profile page;
- an Israeli city is written in Hebrew (`israel_cities.hebrew_location`);
- an open role ends "היום", not "Present";
- the localization pass writes generic skills in Hebrew even when they are
  job-description keywords (only tool, system and technology names stay in
  English). Company names stay exactly as written: on two fresh CVs the
  model turned "Zariz Deliveries" into "זריז הפצות", a guess, and no check
  can tell a guess from a real Hebrew name;
- a skills label left in English ("Core Skills") becomes Hebrew.

Tests: `backend/tests/test_cv_hebrew_docx.py`.

## Layout rules (Ron, 2026-12-04)

**Role | company.** The bar ends the role ("Customer Success Manager |") and
a company that does not fit moves to the next line whole, never starting
with a bar. When both fit, they share one line. Same for degree |
institution. Every template.

**Contact details in a side column.** Asked: with a design that has a side
column (Sage), should the contact details head it, above skills and
languages, and can a parser read them there? Tested on Sage with PyMuPDF,
pdfminer and pdfplumber, counting the email, phone and LinkedIn lines that
come out intact:

| Where | English | Hebrew |
|---|---|---|
| Header (before) | 3 of 3 extractors | 3 of 3 |
| Top of the side column | 3 of 3 | 1 of 3: pdfplumber glued each line to the summary line beside it, pdfminer ran them into one string |

So: on an English CV the contact block heads the side column, with no
heading of its own (Ron); on a Hebrew CV it stays in the header. A line longer than the
column (about 26 characters at 9.5pt, so most `linkedin.com/in/...`
addresses) moves the whole block to the header, because an email or a URL
broken across two lines is not read as one. Contact lines stacked in a
column (Sage, Midnight) all align to the same side; before, each line took
the direction of its own text, so an English email and a Hebrew city sat on
opposite sides.

Tests: `backend/tests/test_cv_hebrew_docx.py` (layout section).
