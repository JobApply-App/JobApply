"""
The CV as a Word file (DOCX), next to the PDF.

Why: our Hebrew PDFs come out of text extraction scrambled (Chromium writes
right-to-left runs in visual order: 0-3 of 27 Hebrew lines intact in three
extractors), while a DOCX stores text in reading order and extracted every
line intact (docs/research/12-cv-rulebook-review.md, founder's decision
2026-12-04). Greenhouse, Lever, Workable and Comeet all accept DOCX.

The file is the plain, parser-first layout of the CV rulebook (rules ג9-ג15,
ד5, ד7): one column, no tables, text boxes, headers or images; Arial; body
10.5pt, section headings 12pt, name 20pt; A4 with 2 cm margins, which give
way to 10pt and 1.27 cm when the CV needs them to fit one page; real Word
bullets; contact details in the body; every Hebrew paragraph set right to
left. Content and order are the PDF's: the same helpers from pdf_builder
pick the contact details (from the profile, never from the model), the
language, the headings, and where the service section goes.
"""
from __future__ import annotations

import io
import re

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt, RGBColor

from backend.services import pdf_builder as pb

_HEBREW = re.compile(r"[֐-׿]")
_FONT = "Arial"
_BODY_PT, _HEAD_PT, _NAME_PT, _TITLE_PT = 10.5, 12, 20, 12
_GREY = RGBColor(0x40, 0x40, 0x40)

# Word rejects a file whose property elements are out of schema order, so
# <w:bidi> goes before the first of these in a paragraph or section.
_AFTER_BIDI_PPR = {qn(t) for t in (
    "w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing",
    "w:mirrorIndents", "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment",
    "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")}
_AFTER_BIDI_SECT = {qn(t) for t in ("w:rtlGutter", "w:docGrid", "w:printerSettings", "w:sectPrChange")}


def _add_bidi(parent, after: set) -> None:
    bidi = OxmlElement("w:bidi")
    for child in parent:
        if child.tag in after:
            child.addprevious(bidi)
            return
    parent.append(bidi)


def _set_run(run, *, size: float, bold: bool = False, colour: RGBColor | None = None) -> None:
    """Size, weight and font for both scripts: Word sets Hebrew from the
    complex-script properties (szCs, bCs, rFonts cs), which python-docx's
    font.size and font.bold do not touch."""
    run.font.name = _FONT
    run.font.size = Pt(size)
    if bold:  # never write "not bold": some readers take any <w:b> as bold
        run.font.bold = True
        run.font.cs_bold = True
    if colour is not None:
        run.font.color.rgb = colour
    if _HEBREW.search(run.text or ""):
        run.font.rtl = True
    rpr = run._r.get_or_add_rPr()
    fonts = rpr.get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        fonts.set(qn(attr), _FONT)
    sz_cs = OxmlElement("w:szCs")
    sz_cs.set(qn("w:val"), str(round(size * 2)))
    rpr.get_or_add_sz().addnext(sz_cs)


class _Writer:
    def __init__(self, rtl: bool, body: float = _BODY_PT, margin_cm: float = 2.0, spacing: float = 1.15):
        self.rtl = rtl
        self.body = body
        self.doc = Document()
        sec = self.doc.sections[0]
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
            setattr(sec, side, Cm(margin_cm))
        if rtl:
            _add_bidi(sec._sectPr, _AFTER_BIDI_SECT)
        normal = self.doc.styles["Normal"]
        normal.font.name = _FONT
        normal.font.size = Pt(body)
        normal.paragraph_format.space_after = Pt(0)
        # Set here, not inherited: the template's document defaults say 1.15
        # (w:line="276"), which the page measurement has to know.
        normal.paragraph_format.line_spacing = spacing
        # python-docx's template marks the file as Word 2010 (mode 14), so Word
        # opens it in "Compatibility Mode", a label a recruiter sees. 15 is the
        # mode of every Word since 2013.
        for c in self.doc.settings.element.iter(qn("w:compatSetting")):
            if c.get(qn("w:name")) == "compatibilityMode":
                c.set(qn("w:val"), "15")
        lang = normal.element.get_or_add_rPr()
        lang_el = OxmlElement("w:lang")
        lang_el.set(qn("w:val"), "en-US")
        lang_el.set(qn("w:bidi"), "he-IL")
        lang.append(lang_el)

    def para(self, parts: list[tuple[str, dict]], *, style: str | None = None,
             before: float = 0, after: float = 0):
        p = self.doc.add_paragraph(style=style) if style else self.doc.add_paragraph()
        p.paragraph_format.space_before = Pt(before)
        p.paragraph_format.space_after = Pt(after)
        if self.rtl:
            # Right to left, and aligned right explicitly: w:jc is fixed to the
            # page (ISO 29500 §17.3.1.13), and with no alignment set Apple's
            # Quick Look and others put a Hebrew paragraph on the left.
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            _add_bidi(p._p.get_or_add_pPr(), _AFTER_BIDI_PPR)
        for text, fmt in parts:
            if text:
                _set_run(p.add_run(text), **fmt)
        return p

    def heading(self, text: str) -> None:
        self.para([(text, {"size": _HEAD_PT, "bold": True})], before=10, after=3)

    def fits_one_line(self, title: str, org: str) -> bool:
        """Whether "title | org" fits on one line of this page."""
        sec = self.doc.sections[0]
        width = (sec.page_width - sec.left_margin - sec.right_margin) / 12700
        return (_text_width(title, self.body, True) + _text_width(f" | {org}", self.body, False)
                <= width)

    def entry(self, title: str, org: str, dates: str, *, org_own_line: bool = False) -> None:
        """Title and organisation on one line, dates on their own line: no
        tab stops, whose alignment flips between Word versions in RTL. When
        one entry of a section is too long for that, every entry of the
        section puts the organisation on the dates line instead, so they all
        read alike (Ron, 2026-12-05: a company that drops a line alone looks
        like a mistake)."""
        if org_own_line:
            self.para([(title, {"size": self.body, "bold": True})], before=5)
            parts = [(org, {"size": self.body})] if org else []
            if dates:
                parts += [(" | " if org else "", {"size": self.body, "colour": _GREY}),
                          (dates, {"size": self.body, "colour": _GREY})]
            if parts:
                self.para(parts)
            return
        parts = [(title, {"size": self.body, "bold": True})]
        if org:
            parts += [(" | ", {"size": self.body}), (org, {"size": self.body})]
        self.para(parts, before=5)
        if dates:
            self.para([(dates, {"size": self.body, "colour": _GREY})])

    def bullets(self, lines: list[str]) -> None:
        for line in lines:
            if str(line or "").strip():
                self.para([(str(line).strip(), {"size": self.body})], style="List Bullet")

    def save(self, title: str, language: str) -> bytes:
        props = self.doc.core_properties
        props.title, props.language, props.author = title, language, ""
        buf = io.BytesIO()
        self.doc.save(buf)
        return buf.getvalue()


# ── One page ──────────────────────────────────────────────────────────────────
# Word has no fit script: a 10.5pt file with 2 cm margins came out about 116%
# of a page for Ron's CV (2026-12-05), every bullet wrapping by a word or two.
# The file is measured before it is sent, and these settings are tried in
# order, within the rulebook (body 10-11pt, margins 1.27 cm or more); then,
# as in the PDF, the last bullet of the oldest role goes, down to one a role,
# then the service bullets. Text width is measured with Helvetica, which has
# Arial's metrics (built into PyMuPDF, so no font file is needed); Hebrew,
# which Helvetica lacks, with Arial or Liberation Sans when installed.
# (body pt, margin cm, line spacing). Line spacing is Word's multiple of a
# single line, and a single Arial line is 1.15 of the font size, so 1.15
# spacing takes 1.32 of it. A first version measured 1.15 and missed that the
# template's defaults add the second 1.15: a file it called 98% was ~113%.
_FIT_STEPS = ((10.5, 2.0, 1.15), (10.5, 1.5, 1.15), (10.0, 1.5, 1.15),
              (10.0, 1.27, 1.15), (10.0, 1.27, 1.0))
_SINGLE_LINE = 1.15     # Arial's line height (ascent + descent + gap) per point of size
_SAFETY = 0.97          # Word's own line breaking differs a little from this measurement
_BULLET_INDENT_PT = 18  # python-docx's List Bullet: text starts 0.25" in
_HEBREW_FONTS = ("/System/Library/Fonts/Supplemental/Arial.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                 "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf")
_fonts: dict = {}


def _font(kind: str):
    import os
    import pymupdf
    if kind not in _fonts:
        if kind == "he":
            path = next((f for f in _HEBREW_FONTS if os.path.exists(f)), None)
            _fonts[kind] = pymupdf.Font(fontfile=path) if path else None
        else:
            _fonts[kind] = pymupdf.Font("hebo" if kind == "bold" else "helv")
    return _fonts[kind]


def _text_width(text: str, size: float, bold: bool) -> float:
    if not _HEBREW.search(text):
        return _font("bold" if bold else "regular").text_length(text, fontsize=size)
    he = _font("he")
    return he.text_length(text, fontsize=size) if he else len(text) * size * 0.55


def _height(doc) -> tuple[float, float]:
    """(content height, page height available), in points."""
    sec = doc.sections[0]
    width = (sec.page_width - sec.left_margin - sec.right_margin) / 12700
    total = 0.0
    for p in doc.paragraphs:
        avail = width - (_BULLET_INDENT_PT if p.style.name == "List Bullet" else 0)
        lines, cur, top = 1, 0.0, 0.0
        for r in p.runs:
            size = r.font.size.pt if r.font.size else 10.5
            top = max(top, size)
            for i, word in enumerate(r.text.split(" ")):
                gap = _text_width(" ", size, bool(r.bold)) if (i or cur) else 0.0
                w = _text_width(word, size, bool(r.bold))
                if cur and word and cur + gap + w > avail:
                    lines, cur = lines + 1, w
                else:
                    cur += gap + w
        pf = p.paragraph_format
        spacing = pf.line_spacing or doc.styles["Normal"].paragraph_format.line_spacing or 1.15
        total += (lines * (top or 10.5) * _SINGLE_LINE * spacing
                  + (pf.space_before.pt if pf.space_before is not None else 0)
                  + (pf.space_after.pt if pf.space_after is not None else 0))
    return total, (sec.page_height - sec.top_margin - sec.bottom_margin) / 12700


def _cut_one(cv: dict) -> bool:
    """Drop one bullet, in the PDF fit script's order: the older roles' last
    bullets down to one a role, oldest first; then a service bullet; then the
    latest role's, down to three, then to one."""
    roles = [e for e in (cv.get("experience") or []) if isinstance(e, dict)][:5]

    def cut(e: dict, floor: int) -> bool:
        bullets = [b for b in (e.get("bullets") or [])[:6] if str(b or "").strip()]
        if len(bullets) > floor:
            e["bullets"] = bullets[:-1]
            return True
        return False

    if any(cut(e, 1) for e in reversed(roles[1:])):
        return True
    mil = cv.get("military_service")
    if isinstance(mil, dict) and mil.get("key_responsibilities"):
        mil["key_responsibilities"] = list(mil["key_responsibilities"])[:3][:-1]
        return True
    return bool(roles) and (cut(roles[0], 3) or cut(roles[0], 1))


def build_docx(cv_data: dict, *, user_id: str, cv_locale: str | None = None,
               contact: dict | None = None) -> bytes:
    """Render cv_data as a one-column, ATS-safe DOCX on one A4 page. Returns
    the file's bytes."""
    import copy
    import logging
    from backend.models.cv import normalize_cv

    cv = normalize_cv(cv_data, context="docx_builder")
    cv = {k: v for k, v in cv.items() if k not in pb._CONTACT_KEYS}
    contact = contact if contact is not None else pb._load_contact(user_id)
    locale = cv_locale if cv_locale in pb._LABELS else pb.detect_cv_locale(cv)
    contact = pb.localize_contact(contact, locale)
    L = pb._labels(locale)
    log = logging.getLogger(__name__)

    cv = copy.deepcopy(cv)
    cut = 0
    while True:
        for body, margin, spacing in _FIT_STEPS:
            w, doc_title = _render(cv, contact, locale, L, body=body, margin_cm=margin, spacing=spacing)
            needed, page = _height(w.doc)
            page *= _SAFETY
            if needed <= page:
                break
        if needed <= page or not _cut_one(cv):
            break
        cut += 1
    if cut:
        log.info("[docx_builder] %d bullet(s) of the oldest roles left out to fit one page", cut)
    if needed > page:
        log.warning("[docx_builder] CV still about %.0f%% of a page at 10pt, 1.27 cm margins, single spacing",
                    100 * needed / page)
    return w.save(doc_title, "he-IL" if locale == "he" else "en-US")


def _render(cv: dict, contact: dict, locale: str, L: dict, *, body: float, margin_cm: float,
            spacing: float = 1.15):
    """The CV laid out in Word at one body size and margin. Returns the
    writer and the document's title."""
    from backend.models.cv import education_note

    w = _Writer(rtl=locale in pb._RTL_LOCALES, body=body, margin_cm=margin_cm, spacing=spacing)

    name = str(contact.get("name") or "").strip()
    w.para([(name, {"size": _NAME_PT, "bold": True})])
    title = str((cv.get("header") or {}).get("target_title") or "").strip()
    if title:
        w.para([(title, {"size": _TITLE_PT})], before=2)
    details = [str(contact.get(k) or "").strip() for k in ("email", "phone", "linkedin", "location")]
    details = [d for d in details if d]
    if details:
        w.para([(" | ".join(details), {"size": w.body})], before=4)

    summary = str(cv.get("summary") or "").strip()
    if summary:
        w.heading(L["summary"])
        w.para([(summary, {"size": w.body})])

    experience = [e for e in (cv.get("experience") or []) if isinstance(e, dict)][:5]
    mil = cv.get("military_service")
    roles = [(str(e.get("role") or "").strip(), str(e.get("company") or "").strip()) for e in experience]
    if mil and mil.get("role_title"):
        roles.append((str(mil.get("role_title") or "").strip(), str(mil.get("unit_type") or "").strip()))
    org_own_line = not all(w.fits_one_line(t, o) for t, o in roles if o)
    if experience:
        w.heading(L["experience"])
        for e in experience:
            w.entry(str(e.get("role") or "").strip(), str(e.get("company") or "").strip(),
                    pb._format_year_range(e.get("dates", ""), L["present"]), org_own_line=org_own_line)
            w.bullets((e.get("bullets") or [])[:6])

    def service() -> None:
        if not mil or not mil.get("role_title"):
            return
        w.heading(pb._service_label(mil, L))
        w.entry(str(mil.get("role_title") or "").strip(), str(mil.get("unit_type") or "").strip(),
                pb._format_year_range(mil.get("dates", ""), L["present"]), org_own_line=org_own_line)
        w.bullets((mil.get("key_responsibilities") or [])[:3])

    # Same placement as the PDF (research 06 §43, §48): service with lines of
    # its own reads as experience; a single line goes after Education.
    if pb._military_has_detail(mil):
        service()

    education = [d for d in (cv.get("education") or []) if isinstance(d, dict)][:3]
    if education:
        w.heading(L["education"])
        edu_own_line = not all(w.fits_one_line(str(d.get("degree") or "").strip(), str(d.get("institution") or "").strip())
                               for d in education if str(d.get("institution") or "").strip())
        for d in education:
            w.entry(str(d.get("degree") or "").strip(), str(d.get("institution") or "").strip(),
                    pb._format_year_range(d.get("dates", ""), L["present"]), org_own_line=edu_own_line)
            honors = education_note(d.get("honors"))
            if honors:
                w.para([(honors, {"size": w.body})])
            if str(d.get("coursework") or "").strip():
                w.para([(f'{L["relevant"]} {str(d["coursework"]).strip()}', {"size": w.body})])

    if not pb._military_has_detail(mil):
        service()

    categories = [c for c in ((cv.get("skills") or {}).get("categories") or []) if isinstance(c, dict)][:4]
    rows = [(pb.skill_label(str(c.get("label") or "").strip(), locale),
             [str(s).strip() for s in (c.get("items") or [])[:pb._SKILLS_ITEMS_PER_CATEGORY_CAP] if str(s).strip()])
            for c in categories]
    rows = [(label, items) for label, items in rows if items]
    if rows:
        w.heading(L["skills"])
        for label, items in rows:
            # Commas, no brackets (rule ב26): brackets break the reading order.
            parts = [(f"{label}: ", {"size": w.body, "bold": True})] if label else []
            w.para(parts + [(", ".join(items), {"size": w.body})], after=2)

    langs = []
    for lang in (cv.get("languages") or [])[:5]:
        if not isinstance(lang, dict):
            continue
        lname, level = str(lang.get("language") or "").strip(), str(lang.get("level") or "").strip()
        if locale == "he":
            lname = pb._HE_LANGUAGE_NAMES.get(lname.lower(), lname)
            level = pb._HE_LANGUAGE_LEVELS.get(level.lower(), level)
        if lname:
            langs.append((lname, level))
    if langs:
        w.heading(L["languages"])
        for lname, level in langs:
            w.para([(lname, {"size": w.body, "bold": True}),
                    (f": {level}" if level else "", {"size": w.body})])

    volunteering = str(cv.get("volunteering") or "").strip()
    if volunteering:
        w.heading(L["volunteering"])
        w.para([(volunteering, {"size": w.body})])

    doc_title = f"{name} - {'קורות חיים' if locale == 'he' else 'CV'}" if name else "CV"
    return w, doc_title
