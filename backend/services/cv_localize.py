"""
Localize a finished CV into professional Israeli-market Hebrew.

Why a separate step
-------------------
The tailoring prompt is built around mirroring the job description: its
keywords, its title, its skill names. When the JD is in English, that pull
beat the "write in Hebrew" directive — a CV generated in Hebrew came back
with Hebrew bullets under English role titles, English skill categories,
English education and an English target title (founder's export,
2026-10-29). A dedicated pass that does only this, with its own style guide,
is reliable where one instruction among hundreds was not.

What "Hebrew" means here
------------------------
Not a literal translation. Israeli CVs, in tech especially, are written in
Hebrew sentences that keep the industry's own English terms (Customer
Success, Onboarding, B2B SaaS, UAT, API) — that is how the market speaks,
and it is also what keeps an English job description's keywords findable by
an applicant tracking system: a CV that renders "Onboarding" as "קליטה"
stops matching the posting that asked for Onboarding (keyword overlap fell
to 2/40 on exactly that CV). Words with a natural Hebrew professional term
use it; calques ("מקצועי" for "professional", "אחראי על" chains) are out.

Safety
------
The pass may change wording only. It is rejected — and the input CV kept,
loudly logged — when it changes any number, date, company name, or the
number of roles, bullets, degrees or skill groups.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

_MODEL = "claude-sonnet-4-6"
_NAME_MODEL = "claude-haiku-4-5"

_SYSTEM = """\
You are a senior Israeli CV editor. You turn a finished CV (JSON) into the \
professional Hebrew an Israeli recruiter expects, written by a native \
speaker for the Israeli job market, never a literal translation.

STYLE
- Summary ("תקציר"): 2-3 lines, concrete, in the job's key terms where the \
CV already says that work. No filler ("בעל/ת מוטיבציה גבוהה", "יחסי אנוש מצוינים" are banned).
- Bullets: choose the form line by line, the way Israeli recruiters write:
  - what the role covered (scope, ongoing work, systems, volumes) opens with \
a verbal noun: "ניהול תיק של 45 לקוחות עסקיים", "הטמעת מערכת CRM בשלושה \
סניפים", "קליטת 300 חשבוניות בחודש". This is the default.
  - a specific result the candidate personally drove (the CV line itself \
says they started, built or changed something, with an outcome) may open with a first-person past \
verb, to make the contribution theirs: "יזמתי תהליך קליטה שקיצר את זמן \
ההכשרה בשבועיים". Use it for the strongest one or two lines of a role, \
not for every line.
  - never "אני", never third person ("הוביל", "ניהל"), never "אחראי/ת על". \
Do not open three lines in a row with the same word.
  Keep every number and result exactly. One idea per bullet, tight Hebrew, \
no longer than its source line and never over 150 characters.
- Use the established Hebrew professional term when one exists \
(Team Lead → ראש צוות; Account Manager → מנהל/ת לקוחות; Implementation → \
הטמעה; Partnerships → שותפויות; Stakeholders → ממשקים / בעלי עניין; \
Project Management → ניהול פרויקטים; Intern → מתמחה / סטודנט/ית; \
Bachelor's degree / B.A. → תואר ראשון (B.A.); Master's → תואר שני).
- Never calque: "Professional summary" is "תקציר", not "סיכום מקצועי"; \
"Experience" is "ניסיון תעסוקתי"; "delivered" is not "סיפקתי" when it \
means "הובלתי / השלמתי".

SAME CLAIM, SAME SIZE
You translate; you never add a claim. Each Hebrew line says the same act at \
the same size as the line it comes from. A plain verb stays plain: "deployed \
with Docker and GitHub Actions" or "פריסה עם Docker ו-GitHub Actions" is \
"פריסה", never "הקמת תהליכי CI/CD" or "הטמעת תהליכי CI/CD". Use "הקמת", \
"בניית", "הטמעת", "פיתוח" or "יזמתי" only when the CV line already says the \
candidate built, implemented, developed or started that thing. A KEY_TERM \
is kept in English where the CV already has it; never add one to a line \
that does not already say that work, and never turn a tool into a process \
("GitHub Actions" is not "תהליכי CI/CD").

KEEP IN ENGLISH, inside the Hebrew sentence, exactly as written:
- Every term in KEY_TERMS below (the job description's own keywords), \
for example "ניהול תהליכי Onboarding", "בדיקות UAT", "לקוחות B2B SaaS". This is \
how Israeli tech writes, and it keeps the CV findable by an applicant \
tracking system searching the posting's words.
- Product, project, tool and technology names (Jira, Postman, \
Monday.com, Salesforce, Priority, Excel, CRM, API), certifications, and acronyms.

FIELDS
- header.target_title: a Hebrew title; when it is an industry title that \
Israel uses in English, keep that term inside it ("מומחה/ית הטמעה \
טכנולוגית", "ראש צוות Customer Success").
- experience[].role: Hebrew, same rule.
- experience[].company: the company's established Hebrew name when Israelis \
know it by one ("Bank Leumi" → "בנק לאומי", "Mizrahi Tefahot" → "מזרחי \
טפחות"); a company with no Hebrew name stays exactly as written. Never \
transliterate a name that has no Hebrew form.
- education[].degree: Hebrew with the degree letters ("תואר ראשון (B.A.) \
במנהל עסקים וחדשנות דיגיטלית"). education[].institution: the institution's \
Hebrew name when it has one ("אוניברסיטת רייכמן", "הטכניון"); a foreign \
institution keeps its name.
- skills.categories[].label: Hebrew ("Core Skills" → "כישורי ליבה"). \
items: every generic skill in Hebrew, even when it is a KEY_TERM \
("Customer retention" → "שימור לקוחות", "Double-entry bookkeeping" → \
"הנהלת חשבונות כפולה"); only tool, system and technology names and \
acronyms stay in English (Priority, Excel, CRM, SQL).
- military_service: Hebrew role and unit as the IDF names them. When the \
entry is national service (שירות לאומי) or civic service (שירות אזרחי), keep \
it as that kind of service and name the role and organisation the way that \
service does; never turn it into military service. A rank in brackets \
becomes the Hebrew rank (Captain → סרן, Major → רס״ן, Lieutenant Colonel → \
סא״ל); never add a rank that is not there.
- languages: leave as they are.

GENDER
{gender_rule}

PUNCTUATION
Never use the em dash (U+2014) or the en dash (U+2013); it is the most recognisable mark of \
machine-written Hebrew. Use a comma, a colon, a plain hyphen or two sentences.

OUTPUT
Return ONLY the same JSON object with the same keys, the same number of \
roles, bullets, degrees and skill groups, in the same order. Change wording \
only: every number, date and URL stays exactly as it is, and a company name \
changes only to its Hebrew name. \
Write Hebrew acronyms with the gershayim ״ (צה״ל, בע״מ), never a plain \
double quote, which breaks the JSON.\
"""

_GENDER_RULES = {
    "m": "The candidate writes in the masculine form: use masculine titles (מנהל, מומחה, ראש צוות).",
    "f": "The candidate writes in the feminine form: use feminine titles (מנהלת, מומחית, ראש צוות).",
    None: (
        "The candidate's grammatical gender is unknown, so do not guess it from "
        "the name or anything else. Prefer titles that are the same in both "
        "genders (ראש צוות, ראש תחום); when a title is gendered, use the slash "
        "form (מנהל/ת לקוחות, מומחה/ית הטמעה)."
    ),
}

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_HEBREW = re.compile(r"[\u0590-\u05FF]")
_HEBREW_NAME = re.compile(r"^[\u05D0-\u05EA\u05F3\u05F4'\- ]{2,60}$")


def _shape(cv: dict) -> tuple:
    exp = cv.get("experience") or []
    return (
        len(exp),
        tuple(len(e.get("bullets") or []) for e in exp if isinstance(e, dict)),
        len(cv.get("education") or []),
        len((cv.get("skills") or {}).get("categories") or []),
    )


def _facts(cv: dict) -> dict:
    """What a localization must not touch: numbers anywhere in the prose,
    dates, and company names."""
    text = json.dumps(
        {k: cv.get(k) for k in ("summary", "experience", "military_service")},
        ensure_ascii=False,
    )
    exp = cv.get("experience") or []
    return {
        "numbers": sorted(_NUMBER.findall(text)),
        "companies": [str(e.get("company") or "") for e in exp if isinstance(e, dict)],
        "dates": [str(e.get("dates") or "") for e in exp if isinstance(e, dict)]
                 + [str(e.get("dates") or "") for e in cv.get("education") or [] if isinstance(e, dict)],
    }


def validate_localization(before: dict, after: dict) -> Optional[str]:
    """None when `after` is a faithful localization of `before`, else why not."""
    if not isinstance(after, dict):
        return "not a JSON object"
    if _shape(before) != _shape(after):
        return f"structure changed {_shape(before)} -> {_shape(after)}"
    fb, fa = _facts(before), _facts(after)
    if fb["dates"] != fa["dates"]:
        return "dates changed"
    # A company may take its Hebrew name, never another Latin one.
    for b, a in zip(fb["companies"], fa["companies"]):
        if a != b and not _HEBREW.search(a):
            return "companies changed"
    if fb["numbers"] != fa["numbers"]:
        lost = sorted(set(fb["numbers"]) - set(fa["numbers"]))
        added = sorted(set(fa["numbers"]) - set(fb["numbers"]))
        return f"numbers changed (lost {lost}, added {added})"
    return None


async def localize_cv_to_hebrew(
    cv_data: dict,
    jd_text: str,
    key_terms: list[str],
    *,
    gender: Optional[str] = None,
    user_id: Optional[str] = None,
) -> dict:
    """
    The CV in professional Hebrew, or the input unchanged (with an error
    logged) when the model's output is unusable or changes a fact.
    """
    from backend.services.llm_client import call_llm
    from backend.utilities.json_repair import parse_json_robust

    system = _SYSTEM.replace("{gender_rule}", _GENDER_RULES.get(gender, _GENDER_RULES[None]))
    terms = ", ".join(dict.fromkeys(t for t in key_terms if t)) or "(none extracted)"
    user_msg = (
        f"KEY_TERMS (keep in English): {terms}\n\n"
        f"JOB DESCRIPTION (for terminology only, do not copy from it):\n{(jd_text or '')[:4000]}\n\n"
        f"CV JSON:\n{json.dumps(cv_data, ensure_ascii=False)}"
    )
    try:
        result = await call_llm(
            system=system,
            messages=[{"role": "user", "content": user_msg}],
            model=_MODEL,
            max_tokens=6000,
            temperature=0.2,
            purpose="cv_localize_he",
            user_id=user_id,
        )
        raw = result.text.strip()
        start, end = raw.find("{"), raw.rfind("}")
        localized = parse_json_robust(raw[start:end + 1] if start != -1 else raw, context="cv_localize")
    except Exception as exc:
        logger.error("[cv_localize] Hebrew pass failed for user=%s — CV left as generated: %s", user_id, exc)
        return cv_data

    problem = validate_localization(cv_data, localized)
    if problem:
        logger.error("[cv_localize] Hebrew pass rejected for user=%s (%s) — CV left as generated",
                     user_id, problem)
        return cv_data

    # Fields the pass must never own, whatever it returned.
    for key in ("header",):
        if isinstance(cv_data.get(key), dict) and isinstance(localized.get(key), dict):
            localized[key] = {**cv_data[key], "target_title": localized[key].get("target_title")
                              or cv_data[key].get("target_title")}
    localized["languages"] = cv_data.get("languages", localized.get("languages"))
    # The AI-marker scrub in tailor.py runs before this pass, so anything the
    # Hebrew model wrote (long dashes above all) used to reach the PDF
    # unscrubbed. Scrub the localized output itself.
    return _scrub(localized)


def _scrub(data):
    """Recursively apply the shared AI-marker scrubber to every string."""
    from backend.utilities.ai_scrubber import clean_ai_text
    if isinstance(data, str):
        return clean_ai_text(data)
    if isinstance(data, list):
        return [_scrub(x) for x in data]
    if isinstance(data, dict):
        return {k: _scrub(v) for k, v in data.items()}
    return data


async def suggest_hebrew_name(name: str, *, user_id: Optional[str] = None) -> str:
    """
    A suggested Hebrew spelling of an English name, for the user to confirm
    or correct before a Hebrew CV (founder, 2026-12-04). "" when there is no
    name, the call fails, or the answer is not a plain Hebrew name: the
    question is then asked with an empty field.
    """
    from backend.services.llm_client import call_llm

    name = str(name or "").strip()
    if not name:
        return ""
    if _HEBREW.search(name):
        return name if _HEBREW_NAME.match(name) else ""
    try:
        result = await call_llm(
            system=(
                "Write the person's name the way an Israeli writes it in Hebrew "
                "letters: a Hebrew first name in its Hebrew form (Maya -> מאיה, "
                "Orna -> אורנה), a surname by its usual Israeli spelling (Biton -> "
                "ביטון, Dabush -> דבוש). Reply with the name only."
            ),
            messages=[{"role": "user", "content": name[:80]}],
            model=_NAME_MODEL,
            max_tokens=40,
            temperature=0,
            purpose="hebrew_name_suggestion",
            user_id=user_id,
        )
    except Exception as exc:
        logger.warning("[cv_localize] Hebrew name suggestion failed for user=%s: %s", user_id, exc)
        return ""
    suggestion = " ".join(result.text.strip().strip('"').split())
    return suggestion if _HEBREW_NAME.match(suggestion) else ""
