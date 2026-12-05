"""
The CV as a Word file (DOCX), next to the PDF.

Why: our Hebrew PDFs come out of text extraction scrambled (Chromium writes
right-to-left runs in visual order: 0-3 of 27 Hebrew lines intact in three
extractors), while a DOCX stores text in reading order and extracted every
line intact (docs/research/12-cv-rulebook-review.md, founder's decision
2026-12-04). Greenhouse, Lever, Workable and Comeet all accept DOCX.

The file is the plain, parser-first layout of the CV rulebook (rules ג9-ג15,
ד5, ד7): one column, no tables, text boxes, headers or images; Arial; body
10.5pt, section headings 12pt, name 20pt; A4 with 2 cm margins; real Word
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
    def __init__(self, rtl: bool):
        self.rtl = rtl
        self.doc = Document()
        sec = self.doc.sections[0]
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
            setattr(sec, side, Cm(2.0))
        if rtl:
            _add_bidi(sec._sectPr, _AFTER_BIDI_SECT)
        normal = self.doc.styles["Normal"]
        normal.font.name = _FONT
        normal.font.size = Pt(_BODY_PT)
        normal.paragraph_format.space_after = Pt(0)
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

    def entry(self, title: str, org: str, dates: str) -> None:
        """Title and organisation on one line, dates on their own line: no
        tab stops, whose alignment flips between Word versions in RTL."""
        parts = [(title, {"size": _BODY_PT, "bold": True})]
        if org:
            parts += [(" | ", {"size": _BODY_PT}), (org, {"size": _BODY_PT})]
        self.para(parts, before=5)
        if dates:
            self.para([(dates, {"size": _BODY_PT, "colour": _GREY})])

    def bullets(self, lines: list[str]) -> None:
        for line in lines:
            if str(line or "").strip():
                self.para([(str(line).strip(), {"size": _BODY_PT})], style="List Bullet")

    def save(self, title: str, language: str) -> bytes:
        props = self.doc.core_properties
        props.title, props.language, props.author = title, language, ""
        buf = io.BytesIO()
        self.doc.save(buf)
        return buf.getvalue()


def build_docx(cv_data: dict, *, user_id: str, cv_locale: str | None = None,
               contact: dict | None = None) -> bytes:
    """Render cv_data as a one-column, ATS-safe DOCX. Returns the file's bytes."""
    from backend.models.cv import education_note, normalize_cv

    cv = normalize_cv(cv_data, context="docx_builder")
    cv = {k: v for k, v in cv.items() if k not in pb._CONTACT_KEYS}
    contact = contact if contact is not None else pb._load_contact(user_id)
    locale = cv_locale if cv_locale in pb._LABELS else pb.detect_cv_locale(cv)
    contact = pb.localize_contact(contact, locale)
    L = pb._labels(locale)
    w = _Writer(rtl=locale in pb._RTL_LOCALES)

    name = str(contact.get("name") or "").strip()
    w.para([(name, {"size": _NAME_PT, "bold": True})])
    title = str((cv.get("header") or {}).get("target_title") or "").strip()
    if title:
        w.para([(title, {"size": _TITLE_PT})], before=2)
    details = [str(contact.get(k) or "").strip() for k in ("email", "phone", "linkedin", "location")]
    details = [d for d in details if d]
    if details:
        w.para([(" | ".join(details), {"size": _BODY_PT})], before=4)

    summary = str(cv.get("summary") or "").strip()
    if summary:
        w.heading(L["summary"])
        w.para([(summary, {"size": _BODY_PT})])

    experience = [e for e in (cv.get("experience") or []) if isinstance(e, dict)][:5]
    if experience:
        w.heading(L["experience"])
        for e in experience:
            w.entry(str(e.get("role") or "").strip(), str(e.get("company") or "").strip(),
                    pb._format_year_range(e.get("dates", ""), L["present"]))
            w.bullets((e.get("bullets") or [])[:6])

    mil = cv.get("military_service")

    def service() -> None:
        if not mil or not mil.get("role_title"):
            return
        w.heading(pb._service_label(mil, L))
        w.entry(str(mil.get("role_title") or "").strip(), str(mil.get("unit_type") or "").strip(),
                pb._format_year_range(mil.get("dates", ""), L["present"]))
        w.bullets((mil.get("key_responsibilities") or [])[:3])

    # Same placement as the PDF (research 06 §43, §48): service with lines of
    # its own reads as experience; a single line goes after Education.
    if pb._military_has_detail(mil):
        service()

    education = [d for d in (cv.get("education") or []) if isinstance(d, dict)][:3]
    if education:
        w.heading(L["education"])
        for d in education:
            w.entry(str(d.get("degree") or "").strip(), str(d.get("institution") or "").strip(),
                    pb._format_year_range(d.get("dates", ""), L["present"]))
            honors = education_note(d.get("honors"))
            if honors:
                w.para([(honors, {"size": _BODY_PT})])
            if str(d.get("coursework") or "").strip():
                w.para([(f'{L["relevant"]} {str(d["coursework"]).strip()}', {"size": _BODY_PT})])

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
            parts = [(f"{label}: ", {"size": _BODY_PT, "bold": True})] if label else []
            w.para(parts + [(", ".join(items), {"size": _BODY_PT})], after=2)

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
            w.para([(lname, {"size": _BODY_PT, "bold": True}),
                    (f": {level}" if level else "", {"size": _BODY_PT})])

    volunteering = str(cv.get("volunteering") or "").strip()
    if volunteering:
        w.heading(L["volunteering"])
        w.para([(volunteering, {"size": _BODY_PT})])

    doc_title = f"{name} - {'קורות חיים' if locale == 'he' else 'CV'}" if name else "CV"
    return w.save(doc_title, "he-IL" if locale == "he" else "en-US")
