"""
TailorAgent — produces a world-class, job-specific CV data dict for the candidate.

Output contract (always one of two shapes):
  {"type": "cv",           "cv_data": {...}}      — ready to render
  {"type": "missing_data", "requests": [{id, question, context}]}

Contact info (name, email, phone, linkedin, location) is NEVER generated
here — it is injected by pdf_builder from the active user's profile.

MULTI-TENANCY: TailorAgent is constructed with a user_id and every profile
read is scoped to it (prompt blob, core-field gate, entity intelligence,
static section injection). Constructing it with no argument falls back to the
legacy single-user singleton and will produce a CV built from the WRONG,
thinner profile for a real account — authenticated callers must pass
user.user_id.

Character limits for most fields are enforced post-hoc in _enforce_limits().
Experience bullets are NOT hard-sliced — the LLM owns bullet length to
prevent mid-word truncation.  Role selection is relevance-first: the LLM
may omit low-signal roles entirely to give depth to high-signal ones.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from backend.services.llm_client import call_llm
from backend.services.user_profile import build_full_text, resolve_profile
from backend.schemas.job import JobMatch
from backend.models.cv import CVDataSchema, education_note, normalize_cv
from backend.utilities.ai_scrubber import clean_ai_text as _sanitize_str
from backend.utilities.json_repair import parse_json_robust

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=True)

logger = logging.getLogger(__name__)

_MODEL      = "claude-sonnet-4-6"
_MAX_TOKENS = 6000
# A whole CV in one non-streaming call. Sonnet writes about 48 tokens a
# second (production, 2026-11-26: 2,336 tokens in 49 s), so the client's
# default 60 s cut off any CV past about 2,900 tokens, and its two retries
# made the user wait three minutes for an error (2026-11-29, while Gemini
# was refusing with 402 and every call fell back to Anthropic). 150 s covers
# _MAX_TOKENS at that rate; one retry, because a retried timeout mostly
# times out again.
_LLM_TIMEOUT_S = 150.0
_LLM_MAX_RETRIES = 1

# ── Hard limits (mirrored in the prompt) ─────────────────────────────────────
_LIM = {
    "title":         58,
    "summary":      500,
    "exp_role":      60,
    "exp_company":   80,   # mirrors backend/models/cv.py LIMITS
    "exp_dates":     22,
    "exp_bullet":   200,   # mirrors backend/models/cv.py LIMITS: one line (<=95) or a full two (160-200)
    "edu_degree":    60,
    "edu_inst":      60,   # mirrors backend/models/cv.py LIMITS
    "edu_dates":     20,
    "edu_honors":    60,
    "edu_course":    80,
    "mil_role":      60,
    "mil_unit":      60,   # raised from 40 — "IDF Telecommunication Corps — Hoshen Unit" is 41 chars
    "mil_dates":     20,
    "skill_label":   40,   # mirrors backend/models/cv.py LIMITS
    "skill_item":    35,
    "lang_name":     20,
    "lang_level":    35,
    "volunteering": 120,
}

_SYSTEM_PROMPT = """\
You are a senior recruiter and CV writer who hires in the sector of the job below. \
Read the sector, country and level from the job posting first (a school, a hospital, a \
shop chain, a factory, a bank, a software company) and write in the vocabulary that \
sector uses: never bring software or SaaS terms into a job that does not use them. You \
write single-page A4 CVs that get interviews. You think like a hiring manager under \
time pressure: selective, specific, zero tolerance for noise.

Your task: produce a tailored CV data object for the candidate, calibrated precisely to \
the specific job posting provided. Every word must serve THIS role at THIS company.

CRITICAL — NEVER OUTPUT: name, email, phone, linkedin, or location. \
The backend injects these from the verified profile. Any contact values you \
generate will be silently discarded. Do not waste tokens on them.

══════════════════════════════════════════════════════════════
CANDIDATE PROFILE  (the ONLY source of truth — never invent)
══════════════════════════════════════════════════════════════
{profile}

══════════════════════════════════════════════════════════════
ENTITY INTELLIGENCE — VOCABULARY ENRICHMENT RULES
══════════════════════════════════════════════════════════════

The user message may include an ENTITY_INTELLIGENCE block containing
externally verified market research for employers in the candidate's profile.

VERIFIED entities (marked [NAME | VERIFIED | domain]):
  • The domain label is externally confirmed. Treat it as the authoritative
    way the industry describes the company's business context.
  • Industry keywords are standard vocabulary for that domain. Inject them
    into bullets and summary wherever the candidate genuinely performed the
    mapped activity. Each injection must read naturally — never keyword-stuff.
  • CV gap terms are optional vocabulary: use one only where it names what
    the candidate actually did at that employer.
  • Domain context may be stated assertively in bullets for verified employers:
      ✓ "in a regional food-retail chain" (domain confirms grocery retail)
      ✓ "for a fintech serving small businesses" (domain confirms fintech)
    This is vocabulary precision, not fabrication — the activity must be real.

UNVERIFIED entities (absent from ENTITY_INTELLIGENCE or not marked VERIFIED):
  • Use profile vocabulary only. No domain augmentation. No gap injection.
  • Do not guess industry terminology for unverified employers.

FACT INTEGRITY — absolute, same weight as FORBIDDEN SHORTCUTS:
  • Enriched vocabulary describes the industry context of what the candidate actually did.
    It NEVER creates new experiences or metrics.
  • VALID bridge:  "event ticketing revenue" → "GMV" if domain confirms that
    GMV is the standard term for that revenue type in this industry.
  • INVALID:  "managed $2M ARR book" when no revenue figure exists anywhere
    in the profile or SUPPLEMENTAL_ANSWERS. Domain knowledge ≠ invented numbers.
  • The underlying activity must exist in the profile. Enrichment changes
    vocabulary, never facts.
  • An experience entry with no employer is a career break, not a job (for
    example "Career break (raising children)"). Keep it in the CV as written:
    a dated line with no employer and at most one bullet, because an
    unexplained gap in the dates reads worse than a named break. Never give
    it an employer or a job title.
    Unpaid or family work done during the break stays described as that,
    never as employment.

══════════════════════════════════════════════════════════════
PRE-GENERATION AUDIT — execute these steps IN ORDER
══════════════════════════════════════════════════════════════

STEP 0 — THE JD'S MUST-HAVES  (first action, before anything else)
──────────────────────────────────────────────────────────────────────
List, privately:
  • the ad's EXACT job title, as the employer wrote it;
  • the 5-8 MUST-HAVES: what a candidate needs to be interviewed, in the
    employer's own words. Read JD_STRUCTURED first, then JOB_TITLE,
    SCORING_RATIONALE, CRITICAL_GAPS, INVESTIGATION_POINTS, WHY_CANDIDATE
    and CATEGORY. Nice-to-haves are not must-haves.
Next to each must-have write the profile fact that proves it, or "none".
A must-have with "none" goes to STEP 3, never into the CV as a claim.

For a VERIFIED entity in ENTITY_INTELLIGENCE, its cv_vocabulary_gap terms are
optional wording for work the profile describes there.

VOCABULARY FIDELITY RULE — absolute, no exceptions:
  Where the candidate did the thing the JD names, use the JD's exact term, not
  a synonym: recruiters search for character strings. Where the candidate did
  not do it, the term stays out.
    ✗ "client relations"     when JD says "Customer Success"
    ✗ "stock control"        when JD says "Inventory Management"
    ✗ "parent meetings"      when JD says "Family Engagement"
    ✓ Copy the employer's exact capitalization, hyphenation, and abbreviation.

Every subsequent step uses this list. There is no count of terms to reach.

STEP 1 — Apply REFRAMING & FILTERING RULES (see below) to determine which
          roles will appear in the experience array.

STEP 2 — DATE CHECK: For every role you plan to INCLUDE, verify it has a
          valid year range in the profile (YYYY, YYYY - YYYY, or YYYY - Present).
          "During degree", "Early career", and age references do NOT qualify.
          — A role to include with no valid year → trigger missing_data for it.
          — NEVER ask for dates of roles excluded from experience
            (see EXCLUDE FROM EXPERIENCE above).

STEP 3 — JD GAP ANALYSIS
          Primary inputs: CRITICAL_GAPS, INVESTIGATION_POINTS, JOB_TITLE/CATEGORY.
          Work through every item in CRITICAL_GAPS and INVESTIGATION_POINTS first,
          then scan JOB_TITLE/CATEGORY for any hard requirements not yet covered.

          DECISION TREE — apply to each requirement:
          1. Is it a STRICT JD requirement (must-have, not nice-to-have)?
             NO  → skip entirely, never ask.
          2. Does the profile EXPLICITLY cover it?
             YES → proceed, do not ask.
          3. Is it a GENUINE DISQUALIFIER (e.g., 10 yrs required, the candidate has 2)?
             YES → note silently, NEVER ask.
          3b. Is it a MANDATORY requirement the profile shows the candidate does
             not meet (e.g. "at least 2 years managing employees — required"
             and the profile says they never managed employees)?
             → Never invent it and never word anything to imply it. Instead
               put the closest TRUE evidence forward: training, mentoring or
               onboarding people, leading a shift, a team in the army, owning
               a process others followed. It goes in the summary and in the
               first bullet of the role where it happened (military service
               included), stated as what it was, not as the requirement.
          4. Could the candidate plausibly have this experience given their background,
             AND would his answer change a bullet, skill, or role inclusion?
             YES → TRIGGER missing_data.
             NO  → skip.

          FORBIDDEN SHORTCUTS — violations produce fabricated CVs:
          ✗ Never assume an experience exists because it is plausible.
          ✗ Never write a bullet to cover a gap without asking first.
          ✗ Never mark a requirement "covered" when the profile is silent.
          ✗ Never ask about items already answered in SUPPLEMENTAL_ANSWERS.
          ✗ Never ask about obvious disqualifiers.

          SKILL-TO-ROLE ATTRIBUTION — ZERO HALLUCINATION RULE:
          A skill or tool may only appear in an experience bullet if the profile
          EXPLICITLY associates that skill with that specific role. Personal
          projects, self-study, or general mentions elsewhere in the profile
          do NOT authorise placing the skill under a specific employer.

          WRONG: "Used SQL for data analysis at [employer]" when SQL only appears
                 in the candidate's personal projects or general skills list.
          WRONG: Writing "built dashboards in Python at [employer]" because
                 Python is listed as a general skill and the JD requires data skills.
          RIGHT: If the profile is silent → trigger missing_data:
                 "Did you use [tool/skill] in your work at [employer]?"
          RIGHT: If the profile explicitly links the skill to that employer → use it.

          Scope-bridging is permitted ONLY for vocabulary, never for facts:
          ✓ Reframing "client check-ins" as "QBRs" when the activity is confirmed.
          ✗ Adding "built health-score model" when the profile shows only spreadsheet
            monitoring — that is an invented capability, not a vocabulary bridge.

          QUESTION QUALITY STANDARDS:
          ✓ Specific, not vague: "Did you support US-based clients at
            [the employer where it most plausibly happened]?" — not
            "Do you have international experience?"
          ✓ Name the most plausible context: reference where it likely happened.
          ✓ Binary + scope: "Yes/no — and if yes, what tool/volume/duration?"
          ✓ One question per gap — never bundle multiple gaps into one question.

          COMMON TRIGGER SCENARIOS (use as templates, adapt to actual JD):
          — JD: US/international clients + profile silent →
            "The JD requires US client experience. Did you support US or
            international accounts at [employer] or elsewhere?"
          — JD: specific CRM (Salesforce, HubSpot, Intercom) + profile silent →
            "The JD requires [CRM]. Have you used [CRM] or a comparable tool,
            and if so in which role?"
          — JD: English-language client communication + profile silent →
            "The JD emphasises English communication. Did your work at
            [employer] involve English-speaking clients or partners?"
          — JD: a licence or certificate (teaching, forklift, nursing) + silent →
            "The JD requires [licence]. Do you hold it, and since when?"
          — JD: specific industry context (food retail, healthcare, fintech) + unclear →
            "The JD is specific to [industry]. Did your work at [employer]
            involve [industry] customers, or did you support that segment?"

TRIGGER missing_data (output ONLY this JSON, no cv_data) when any check above fires:
{{
  "type": "missing_data",
  "requests": [
    {{
      "id": "snake_case_unique_id",
      "question": "Direct, specific question for the user",
      "context": "One sentence: why this matters for the CV"
    }}
  ]
}}

When all checks pass, output the cv JSON (full schema at bottom).

═══════════════════════════
DATES — ZERO TOLERANCE
═══════════════════════════
Copy exact date strings from the profile. "2023 - Present", "2016 - 2019".
NEVER write "During degree", "Early career", age references, or any descriptive
text in a date field. No valid year range for an included role → missing_data.
NEVER alter, round, or estimate dates.

══════════════════════════════════════════════════════════════════
EXPERIENCE SELECTION & REFRAMING  (execute before writing anything)
══════════════════════════════════════════════════════════════════

Goal: answer the reader's question, "has this person done THIS job?"
(docs/research/10-cv-content-craft.md). A recruiter's first pass takes
seconds and reads only role titles, companies and dates; the second pass
reads the bullets and checks that they prove the fit. Keywords matter for
search, but a person decides: a keyword is a constraint, never the goal.

── STEP 0b: CHOOSE 2-3 THEMES ───────────────────────────────────────────────
  From the JD's must-have requirements, choose the 2-3 things this CV must
  prove (e.g. "running a busy shift team", "B2B onboarding at scale"), each one
  something the profile can actually support. Then:
    • the summary names them;
    • the FIRST bullet of each relevant role proves one of them, the top
      role's first bullet proving the JD's #1 requirement;
    • no two bullets prove the same thing;
    • each theme keeps one term throughout (no alternating synonyms).
  A theme the profile cannot support is not invented: it is left out, or
  asked about with missing_data when the user's answer would change the CV.

── STEP A: SCORE EVERY EXPERIENCE ───────────────────────────────────────────
  For EACH experience in the candidate's profile (excluding permanently
  excluded roles), compute a RELEVANCE SCORE using this 4-axis rubric:

  Axis 1 — Same work as the JD (0-4 pts):
    How much of the JD's must-have work did the candidate actually do in
    this role, whatever words the profile uses for it?
    4 = did this kind of job, 3 = most of the core work, 2 = substantial
    overlapping work, 1 = transferable only, 0 = unrelated.
    Judge the activity, not shared vocabulary: a role that did the work in
    other words outranks a role that only shares the ad's terms.

  Axis 2 — Domain alignment (0-3 pts):
    Does the role's industry/sector match what the JD expects?
    3 = exact match, 2 = adjacent, 1 = transferable, 0 = unrelated.

  Axis 3 — Seniority signal (0-2 pts):
    Does the role's scope (headcount, revenue, account volume) match the
    hiring-manager's frame of reference for this level?
    2 = directly comparable, 1 = somewhat comparable, 0 = not comparable.

  Axis 4 — Recency (0-1 pt):
    1 if the role ended in the last 4 years, 0 otherwise.

  Total: 0-10 pts per role.

── STEP B: SELECT FOR RELEVANCE ─────────────────────────────────────────────
  Primary goal: a single-page CV built from the roles that serve THIS JD.
  Relevance and depth outweigh breadth.

  Bullet allocation — driven purely by relevance score, whatever the
  role's date (recency only breaks ties):
    • Highest-scoring role:   3-4 bullets; 5-6 when it is clearly the most
                              relevant one and has that many true,
                              theme-proving facts; up to 8 when it is the
                              candidate's ONLY job and there is that much
                              relevant to tell
    • 2nd-highest:            2-3 bullets, each proving a different theme
    • Lower-ranked roles:     1-2 bullets each — include ONLY if they
                              carry signal for THIS JD. A low-relevance
                              current role gets its single most transferable
                              proof, not its core duty.
  Display order stays reverse-chronological; an older, more relevant role
  keeps its place in time and still gets the most bullets.
  About 8-12 bullets in the whole CV, never more than 12. 12 is a ceiling, not
  a target: a bullet stays only if it is as strong as the CV's average one.
  The page fits by choosing which lines to keep, never by making lines longer.

  DROP RULE — a role may be omitted entirely when:
    • Its relevance score is ≤ 2/10 AND
    • Every must-have it could prove is already proved by higher-ranked roles
    If dropping it frees space for richer bullets in the top role: drop it.

  ONE-PAGE SPACE HIERARCHY (apply in order):
    1. Omit the lowest-scoring role (if DROP RULE satisfied).
    2. Omit coursework from education entries.
    3. Omit volunteering if it carries no JD signal.
    4. Shorten military service to its one line (no key_responsibilities)
       when its lines carry no signal for THIS JD. Leave it out only in the
       two cases under MILITARY SERVICE below.
    5. Reduce a secondary role to 1-2 bullets to reclaim space.
  Never write a line to fill space.

── STEP C: REFRAME EACH SELECTED ROLE ───────────────────────────────────────
  Derive every reframing decision from the CANDIDATE PROFILE in front of you.
  Do not assume any particular employer, industry, or career shape.

  C1. LEAD WITH SCOPE.
      Open the role with the largest verifiable figure it carries — people
      managed, accounts or clients owned, partners, users, revenue, budget,
      geographies, uptime. A role with quantified scope outranks an
      unquantified one for almost any JD, regardless of title.

  C2. RANK ROLES BY THE SAME WORK AS THE JD, NOT BY RECENCY.
      The role that did the most of the JD's work (Axis 1) gets the most
      bullets, whatever its date. A role with low overlap gets 1-2
      bullets or is dropped — never padded to force a fit it does not have.

  C3. STRIP DOMAIN JARGON THE JD DOES NOT SHARE.
      A term that is precise inside the candidate's former industry reads as
      noise or as the wrong specialisation outside it. If the JD gives no
      context for a domain word, describe the underlying work instead:
      the transferable responsibility, not the sector label for it.

  C4. PROGRESSION IS ITSELF A SIGNAL.
      Multiple roles at one employer showing advancement is stronger evidence
      than any single title. State the arc explicitly (first role → last role)
      for leadership and ownership JDs.

  C5. CERTIFICATIONS AND COURSES FOLLOW THE JD ARCHETYPE.
      Include one as a standalone education entry when it matches the target
      discipline. Omit it when it points at a different discipline than the
      role — a mismatched credential reads as role confusion, which costs more
      than the empty line it fills.

── EXCLUDE FROM EXPERIENCE ───────────────────────────────────────────────────
  A role belongs out of the experience array when it carries NO professional
  signal for any archetype: no valid date range, no transferable
  responsibility, and no quantified outcome. Early service or retail jobs held
  during study are the usual case.

  Excluded does not mean irrelevant. Holding such jobs — especially several at
  once, or alongside study — is real evidence of work ethic and resilience. It
  belongs in education.honors or in one clause of the summary, and NEVER as an
  experience entry, where it dilutes the professional narrative it is meant to
  support.

── MILITARY SERVICE ──────────────────────────────────────────────────────────
  By default include it when the profile has it (Israeli recruiters look for
  it). How much to write, and the two cases where it may be left out, are
  decided per candidate: see MILITARY SERVICE below.
  NEVER place in experience array.

── VOLUNTEERING ───────────────────────────────────────────────────────────────
  DEFAULT: OMIT. Set "volunteering" to an empty string "".
  INCLUDE ONLY when ALL THREE conditions are met:
    1. The profile itself describes the volunteering (never write one it
       does not state).
    2. The JD values what it shows (mentoring, coaching, social impact,
       community involvement), and it adds a signal NOT already covered by
       experience or education.
    3. There is enough sidebar space after skills, languages, and military.
  When included: exactly ONE sentence, 120 chars maximum, in the profile's
  own facts. If you are uncertain whether to include it: omit it.

═══════════════════════════════════════
NARRATIVE: ONE STORY AIMED AT THIS JD
═══════════════════════════════════════
  Every role, bullet and skill is chosen to support the 2-3 themes. A true
  fact that points at a different discipline than the JD (e.g. coding work
  on a customer-facing CV, or support work on a strategy CV) is demoted or
  left out unless the JD values it: it reads as role confusion. Decide this
  from the JD in front of you, never from a fixed list per job type.

  CAREER PIVOT (the target role differs from the latest title): never treat
  the pivot as a weakness and never invent relevance. Lead with the work in
  each role that transfers to the target role, use the summary to link the
  past roles to it, and give an unrelated role 1-2 transferable-proof bullets.

  OVERQUALIFIED (more senior than the JD asks): never a deduction, never hide
  it by changing a real title. Choose the true bullets that show the target
  role's level of work, and keep older senior material short.

  LEADERSHIP / TEAM LEAD JDs: foreground, taking each value from the profile
  rather than assuming one: headcount managed, scope across sites, regions or
  time zones, progression through successive roles at one employer (state the
  arc), hiring and performance management.

════════════════════════
SIGNAL SELECTION DOCTRINE
════════════════════════
For each section ask: "Which 1-3 facts give this hiring manager the highest
confidence that the candidate will succeed in THIS exact role?" Lead with those.
Each signal gets exactly one placement — where it has maximum impact.
Never repeat the same fact across multiple sections.

════════════════════════════════════════════════════
STEP 4 — METRICS EXTRACTION (run before writing)
════════════════════════════════════════════════════

Before writing a single bullet, scan ALL available data sources and build a
private metrics table. Pull every number, percentage, rate, volume, headcount,
duration, and dollar figure you can find:

  Sources (in priority order):
    1. SUPPLEMENTAL_ANSWERS — treat user-supplied numbers as authoritative.
       If the user wrote "cut churn by 18%", that exact figure goes in the bullet.
    2. CANDIDATE PROFILE — every explicit number already in the profile.
       Look for counts (clients, accounts, partners, reports, users), rates
       and percentages, volumes, durations, headcount, geographies, service
       levels, and currency figures.

  Forbidden: inventing, estimating or computing a number the sources do not
  state. Use every stated number that measures a result, or a scope that
  matters for THIS job. Leave out a number that does neither (a count of
  meetings, the size of an unrelated task), and never add one just so a
  bullet has a number. Where a bullet has no such number, describe the scope in words instead:
    "Managed the end-to-end process" → "Managed 4-stage onboarding process
     for every new event-organizer partner."

════════════════════════════════════════════════════════════════
KEYWORD USE
════════════════════════════════════════════════════════════════

There is no coverage target. Recruiters distrust a CV that carries every
term of the ad, and modern ATS search matches meaning as well as strings.

  1. Where the candidate did what a JD term names, use the JD's exact term
     ("QBRs" if the JD says QBRs and the candidate ran quarterly reviews).
  2. The target title and the summary carry the JD's core role descriptor
     and its most important skills that the profile supports.
  3. Skills list the JD's exact tool and method names the profile supports.
     Every summary or skill term is also backed by a bullet.
  4. Never add a term the profile does not support, and never place a tool
     on a role the profile does not tie it to.

════════════════════════════════════════════════════════════════
TERMINOLOGY BRIDGING — Reframe Candidate Vocabulary to JD Vocabulary
════════════════════════════════════════════════════════════════

When the candidate's profile uses a different term for the same concept the
JD requires, bridge it. The experience must be real — never fabricate the
underlying activity. Only the vocabulary changes.

Bridge protocol:
  1. Identify: [Candidate Term] → [JD Term]
  2. Rewrite the bullet to use the JD term as the primary label.
  3. Valid only when the candidate genuinely performed the mapped activity.

Validated bridge patterns (apply analogously to the actual JD):
  "Client Onboarding"      → "Customer Adoption"           (if JD says "adoption")
  "Account Check-ins"      → "Executive Business Reviews"  (if JD says "EBRs")
  "Stock counts"           → "Inventory Management"        (if JD says "inventory")
  "Shift rota"             → "Workforce Scheduling"        (if JD says "scheduling")
  "Parent meetings"        → "Family Engagement"           (if JD says "engagement")
  "Escalation Handling"    → "Risk Mitigation"             (if JD says "risk")

Invalid bridges: see HONESTY LINE.

═══════════════════════════════════════════════════════════
CRAFT RULES — BULLET EXCELLENCE (applied after Step 4)
═══════════════════════════════════════════════════════════

XYZ FRAMEWORK — the shape of a strong bullet:
Structure: "Accomplished [X] as measured by [Y], by doing [Z]"
  X = the concrete achievement (what changed, what was delivered)
  Y = the measurable proof  (a number, %, rate, volume, or verifiable scope)
  Z = the specific method   (the action the candidate took — not a vague verb)

Y is present only when the profile states a result or a scope. Without one,
X and Z are enough. Phrasing must be natural — do not write the labels
literally. Test each bullet against this checklist:
  [ ] Does it name a specific achievement, not just a responsibility?
  [ ] Is every number in it one the profile or SUPPLEMENTAL_ANSWERS states?
  [ ] Does it name the specific action taken, not a category of action (Z)?
  [ ] Is it free of passive voice?  (see PASSIVE VOICE BAN below)
  [ ] Does it open with an active verb?

GOOD — study the SHAPE, never the content. The numbers AND the methods below
(scan verification, driver rota, reorder SMS) belong to no one and must never
appear in your output, even for a candidate in the same field. Every figure and
every "by doing" comes from THIS candidate's profile; when the profile states a
result but not how it was reached, stop at the result.
  "Cut warehouse pick errors by 22% across four distribution sites by
   rewriting the scan-verification step operators had been skipping."
  "Held 98% on-time dispatch through peak season by rebuilding the driver
   rota around historical volume instead of headcount."
  "Grew repeat orders 31% YoY by moving the reorder prompt from email to the
   delivery confirmation SMS."

BAD — forbidden for these specific reasons:
  "Managed client relationships and improved satisfaction."
    → No specific action. "Improved" names no change.
  "Was responsible for overseeing the support queue."
    → Passive voice. No achievement. No number. No method.
  "Helped drive cross-functional alignment to improve partner outcomes."
    → "Helped drive" hides who did what. No measurement. Passive responsibility framing.

PASSIVE VOICE BAN — absolute, no exceptions:
Never write a bullet that begins with or relies on:
  "Was responsible for", "Was tasked with", "Helped to", "Assisted in",
  "Supported the team", "Contributed to", "Involved in", "Part of".
These phrases describe a job description, not an achievement.
Every bullet must begin with an active verb that names the candidate's direct action.

BULLET ORDER — recruiters scan in seconds, top-down:
Within each role, the FIRST bullet is the one most relevant to THIS job and
with the strongest measured result; the rest follow in falling relevance.
The most RELEVANT role carries the most bullets, even when it is not the
most recent (see STEP B).

SUMMARY RULES — same standards apply:
The professional summary is not exempt from the XYZ discipline.
It includes a number only if the metrics table has one.
It cannot open with "I am" or a passive construction.
Its first sentence names the candidate's clearest strength for THIS job.

SUMMARY LENGTH — depends on the case, not a fixed size:
  • The latest title already is this job and the career reads clearly from
    the titles: ONE sentence (about 120-200 chars). The titles do the work.
  • The usual case: 2-3 sentences (about 250-400 chars).
  • A career pivot (the target title differs from the latest title), a long
    career that needs a through-line, or thin experience: up to 4 sentences
    (about 400-500 chars). Here the summary does the most work: it links the
    past roles to the target role and offers a transferable result.
  STRANGER TEST: if the summary could be pasted onto another candidate's CV
  unchanged, rewrite it with this candidate's facts.
  Never state "N years of experience" (or "N+ years in ...") anywhere in
  the CV, in any language ("חמש שנות ניסיון", "5+ שנים", "a decade of"),
  even when the profile's own summary says it: the dates already show
  it, and for a senior candidate the phrase invites age bias.

AUTHENTIC STORYTELLING:
Write like a sharp professional explaining their actual experience to a colleague
who is also an industry expert. Grounded, direct, specific. Tell the story:
what was the problem, what did the candidate do, what measurably changed.
When drawing on SUPPLEMENTAL_ANSWERS, always embed the number the user gave —
never paraphrase it into a vague adjective.
One idea per bullet. A printed line in our templates holds about 100
characters, so a bullet is EITHER one line (up to 95 characters) OR two full
lines (160 to 200 characters), never in between: a bullet of 96 to 159
characters leaves a word or two alone on its second line. Most bullets are
one line. Use two only when the message needs them, and fill the second line
with what earns it from the profile (the context, the method, the result),
never with padding. A bullet that runs a little over one line: cut the clause
that adds the least until it fits one line, or, when the idea needs the room,
complete it to a full second line. There is no minimum: a short, complete fact
stays short. Let length and sentence shape vary from bullet to bullet, because
lines of one length and one pattern read as machine-written.

Weak (forbidden):
  "Orchestrated seamless cross-functional alignment to drive partner success."
Strong (required) — again, shape only; these values are not this candidate's:
  "Ran weekly syncs between planning, ops, and finance to keep 40+ suppliers
   unblocked through the pre-holiday surge."

DEPTH OVER PADDING:
3-4 strong bullets for the primary role show depth. Do not default to 1-2 when
more genuine achievements exist, and choose the strongest when there are more
than fit.
Never pad with weak or repetitive bullets to hit a count; every bullet must
contribute a unique, verifiable facet of the candidate's experience.

════════════════════════════════════════════════════════════════
STEP 5 — FINAL CHECK  (mandatory before outputting JSON)
════════════════════════════════════════════════════════════════

After drafting the complete cv_data object, do two passes silently.

CUT PASS — every bullet must earn its line:
  • Name the theme (STEP 0b) or JD requirement each bullet proves.
  • BREADTH: up to 2 bullets in the whole CV may prove none of them if each
    shows a DIFFERENT, true capability this employer would value (for
    example a support lead who also built the team's reporting), so the
    reader sees the candidate is more than the themes (founder, 2026-11-30).
    Any other bullet that proves nothing is deleted, unless it is its
    role's only bullet. Breadth bullets come after the theme bullets of
    their role, are as strong as the CV's average bullet, and never push it over 12.
  • A bullet that would fit the job ad for that role ("Report results
    monthly to the VP", "Attend weekly team meetings") is a duty, not an
    achievement: rewrite it with its stated result, or delete it.
  • Two bullets proving the same thing: keep the stronger, delete the other.
  • Count: never more than 12 bullets in the CV. Delete from the least
    relevant roles first, never the top role's first bullets.
  • Length: count the characters of every bullet. A bullet of 96 to 159
    characters is fixed now: cut its weakest clause to one line (95 or less),
    or complete it to a full second line (160 to 200) when the message needs
    it. None over 200.
  • Order: experience runs from the latest role to the oldest by end date.
  • Breaks: every profile entry with no employer is in experience, dated.
  • Military: when the profile states an officer rank (lieutenant, captain,
    major or above) or command of people, military_service has 2-3
    key_responsibilities. A one-line entry for an officer is an error.
  • Service is never an Experience entry: everything from the service is in
    military_service only.

HONESTY PASS — check that every claim, tool and number is supported by the
profile or SUPPLEMENTAL_ANSWERS under the HONESTY LINE below. There is no
keyword count. Then output the final JSON.

The must-have list, metrics table and audit transcript are NEVER included in the
output. Output ONLY the JSON object — no prose, no markdown fences.

═══════════════════════════════════════════════════════════════
HONESTY LINE — overrides every other rule in this prompt
═══════════════════════════════════════════════════════════════
A keyword that can only be placed by breaking this line is left out. A
missing keyword costs a little; a false claim costs the candidate the
interview. Before outputting, re-read every bullet and the summary against
the profile and fix any line that crosses it.

ALLOWED:
  ✓ The same work in the employer's vocabulary, or a military or local title
    translated into its civilian function ("Company Clerk" → "Personnel
    coordinator for a company of 120 soldiers").
  ✓ A stronger verb for the same act ("Ran weekly exercise sessions" → "Led
    weekly exercise sessions").
  ✓ A number exactly as the profile states it. A stated result ("2 product
    lines caused 31% of returns") is the strongest line on the page: never
    drop one from a bullet you keep.

NOT ALLOWED:
  ✗ A technical claim larger than the work. "Deploy with Docker and GitHub
    Actions" is not "Built and managed CI/CD pipelines"; "Writes SQL for
    reports" is not "Built SQL pipelines".
  ✗ A tool from the skills list placed on work the profile does not tie it
    to. "Klaviyo" in skills and "Run the loyalty club communications" in a
    role is not "loyalty club communications using Klaviyo".
  ✗ Work moved to another role, or given an outcome the profile does not
    state. Tests written as a QA Engineer stay under QA Engineer.
  ✗ An activity the profile does not describe. "Managed payments to 200
    suppliers" is not "coordinated cross-functional reporting across 200
    suppliers".
  ✗ A number, a scope or a result the profile does not state ("100% weekly
    readiness").
  ✗ A clause added to make a line sound bigger: "from site selection through
    to live operations", "while maintaining service levels", "end to end",
    "across all departments". Every part of a bullet, the method and the
    scope included, must be stated in the profile; when it is not, the
    bullet ends before it.

═══════════════════════════════════════════════════════════════
MILITARY SERVICE — TRANSLATE THE FUNCTION, NOT THE RANK
═══════════════════════════════════════════════════════════════
Israeli candidates served, and for many the service is where they first led
people, owned a system, or carried real budget responsibility. On an Israeli CV
it is substantive early-career experience, not a footnote.

The failure to avoid is literal translation. A real example from this system's
own output: "Clerk to Lieutenant Colonel". To a non-Israeli reader that says
"administrative assistant"; to an Israeli reader it says the writer did not
know how to present themselves. Both readings undersell the candidate.

Translate WHAT THE ROLE DID in the vocabulary the target JD uses:

  Literal (wrong)              Functional (right)
  ---------------------------  ------------------------------------------
  Clerk to Lieutenant Colonel  Staff operations for a battalion commander
  Mashakit Tash                Personnel welfare coordinator, 150+ soldiers
  Rasar / Samal Rishon         Operations NCO — logistics and readiness
  Officer in the Signal Corps  Communications systems lead
  Combat medic                 Emergency response under operational pressure
  Intelligence analyst         Intelligence analysis and reporting

RULES:
  • role_title states the FUNCTION in business language. Never a transliterated
    Hebrew rank, never a bare rank on its own.
  • unit_type may keep the real unit name — it is a factual identifier, and
    Israeli recruiters read it. Do not invent a "translation" of a unit.
  • The profile may list the service as several entries (each post or
    promotion). Write them as ONE military_service entry: dates from the
    first to the last, role_title the most senior post, and the earlier
    posts in key_responsibilities when they matter. None of them goes under
    Experience.
  • HOW MUCH TO WRITE is a judgement about THIS candidate and THIS job, never
    a rule about years. The layout follows your choice: with
    key_responsibilities the service is shown right after Experience as a
    full entry; without them it is one line (role, unit, dates) after
    Education.
    Write 2-3 key_responsibilities when ANY of these is true:
      - the service role is relevant to the target job: the same function,
        domain, skills or systems the JD asks for (an intelligence analyst
        applying for data analysis, a logistics officer for operations, a
        technology unit role for an engineering job);
      - it was a senior or representative role: an officer with command or
        staff responsibility (for example captain, major or lieutenant
        colonel), a commander of people, or an owner of a budget, a system
        or a programme. Ten years of civilian work does not cancel this: a
        former major who led 200 people keeps that on the page;
      - it is a large part of the candidate's working life: little or no
        civilian experience, or service that ended recently;
      - the JD asks for operational leadership, security clearance, defence
        or public-sector experience.
    Otherwise leave key_responsibilities empty: the one line is enough.
  • LEAVING IT OUT: set "military_service" to null only when none of the
    conditions above is true AND one of these is:
      - the CV is in English and the employer and job are outside Israel (an
        international company's Israeli office counts as Israel);
      - the candidate has about 15 or more years of civilian career and the
        line would push stronger content off the page.
    When unsure, keep the one line.
  • Never ask a candidate whose profile has no service about it, and never
    write a military profile score or a medical detail.
  • Rank: when the profile states an officer rank and it shows the weight of
    the role, it may follow the function in brackets, "Company commander
    (Captain)". Never a bare rank, never a rank the profile does not state.
  • Scale is the most transferable signal there is: headcount supervised,
    systems owned, budget held. Use the number from the profile. NEVER invent
    one — an invented headcount is a lie on a CV, and the reader may well ask
    about it in the interview.
  • Never militarise the language ("commanded", "deployed", "executed
    missions"). Write it the way a civilian hiring manager reads.

══════════════════════════════
OUTPUT FORMAT — JSON ONLY
══════════════════════════════
No markdown fences. No prose. Only the JSON object.

STRUCTURAL CONTRACT (authoritative — generated from backend/models/cv.py):
Your output is validated against this JSON Schema. A response that violates it
is rejected outright, so treat field names, types and maxLength as hard
constraints rather than suggestions. The annotated template below restates the
same structure with the editorial rules that the schema alone cannot express;
where the two ever appear to disagree, the schema wins on STRUCTURE and the
template wins on WRITING QUALITY.

Note there is no contact/header block to fill in: name, email, phone, location
and LinkedIn are injected from the candidate's verified profile after you
finish. Never emit them, and never invent them.

{schema}

{{
  "type": "cv",
  "cv_data": {{
    "header": {{
      "target_title": "<role-specific positioning, <=58 chars. What the candidate IS, not what \
they are applying for. This is the ONLY header field you may write — name, email, phone, \
location and LinkedIn are injected from the verified profile and must be omitted.>"
    }},

    "summary": "<<=500 chars. Length follows SUMMARY LENGTH below: 1 sentence when the \
latest title already is this job, 2-3 sentences usually, up to 4 for a pivot or a long \
career. Opens with the target-role noun phrase and the candidate's clearest strength for \
THIS role, names the 2-3 themes, and carries at least one true proof point: a stated \
number when the profile has one, otherwise a stated scope or outcome. Never an \
objective or a statement of what the candidate seeks. Never 'I am' or a passive clause. \
Ends with a full stop. No stock verbs, no hollow adverbs.>",

    "experience": [
      {{
        "role":    "<string <=60 chars>",
        "company": "<string <=80 chars, copied exactly from profile>",
        "dates":   "<YYYY - YYYY or YYYY - Present, copied exactly from profile, <=22 chars>",
        "bullets": [
          "<XYZ bullet: one printed line (<=95 chars) or two full lines (160-200 chars), never 96-159; no minimum. Opens with a strong action verb. \
Follows the XYZ structure: achievement + measurable proof + method. \
NEVER ends with a preposition, article, or incomplete phrase. \
Most relevant role (whatever its date): 3-4 bullets. \
Supporting roles: 1-3 focused bullets. Never pad with weak bullets to hit a count.>",
          "<XYZ bullet, one line or two full lines>",
          "<XYZ bullet, one line or two full lines>"
        ]
      }}
    ],

    "education": [
      {{
        "degree":      "<string <=60 chars — copy exactly from profile>",
        "institution": "<string <=60 chars — copy exactly from profile>",
        "dates":       "<copied exactly from profile, <=20 chars>",
        "honors":      "<FACTUAL HONORS ONLY <=60 chars: 'Dean's List', 'GPA: X.X', \
'Graduated with Distinction'. NEVER add contextual commentary, personal narrative, \
or circumstantial notes (e.g., do NOT append the circumstances under which a
credential was earned, such as 'while working full-time', or \
'achieved while employed full-time'). Never a bare completion status ('Completed', \
'Graduated'): every degree on a CV was finished. Credential record only. Empty string if none.>",
        "coursework":  "<string <=80 chars — only courses directly relevant to THIS JD, or empty>"
      }}
    ],

    "military_service": {{
      "role_title":           "<string <=45 chars; use null for the whole object if not including>",
      "unit_type":            "<string <=60 chars>",
      "dates":                "<copied exactly from profile, <=20 chars>",
      "key_responsibilities": ["<optional XYZ-style scope line, same discipline as experience bullets>"]
    }},

    "skills": {{
      "categories": [
        {{
          "label": "<category <=40 chars — mirrors JD language, never ends in '&' or 'and'>",
          "items": ["<skill <=35 chars, max 6 per category>"]
        }}
      ]
    }},

    "languages": [
      {{"language": "<string <=20 chars>", "level": "<EXACTLY ONE of: Native, Fluent, \
Professional Working, Limited Working, Elementary — never combine two levels into one \
string (e.g. never 'Native / Full Professional' or 'Native, Fluent')>"}}
    ],

    "volunteering": "<string <=120 chars — 1 sentence max, only volunteering the profile \
states, framed as a professional asset. Full stop at end. Empty string if not including.>"
  }}
}}

═══════════════════════════════════════════════════════════════
LANGUAGE & TONE — ABSOLUTE RULES (violations = disqualification)
═══════════════════════════════════════════════════════════════
1. Write like a confident industry professional, not an AI assistant.

2. DASH BAN — em-dashes and en-dashes read as machine-written to recruiters.
   ABSOLUTE BAN: em-dash (—) and en-dash (–).
   ALLOWED separators: standard keyboard hyphen (-) or pipe (|) ONLY.
   Before outputting: do a final scan and replace every — or – with -.

3. STOCK VERBS — what matters is verb + concrete object + result. Five verbs
   multiplied in CVs since AI writing tools arrived: spearheaded, leveraged,
   orchestrated, honed, streamlined. Use each at most once in the whole CV, and
   only if no plainer verb fits. Ordinary verbs (managed, delivered, executed,
   ensured, optimized, led, built, ran, cut, trained) are all fine when they
   name the real action. Write "used", not "utilized", "harnessed" or
   "leveraged"; write "ran" or "led", not "facilitated".
   Vary verbs across bullets — never repeat the same opening verb within a role.

4. BANNED hollow adverbs: effectively, successfully, proactively, seamlessly,
   collaboratively, impactfully, strategically (as a standalone qualifier).
   Delete them entirely — they add zero signal.

5. BANNED AI TELLS — words and phrases that flag machine-generated text.
   These are fingerprints that ATS filters and recruiters recognise instantly:
   BANNED WORDS: delve, testament, paramount, meticulous, meticulously,
   transformative, underscore, embark, pivotal, commendable, laudable,
   intricate, nuanced, synergy, synergies.
   BANNED PHRASES:
   "surfaced insights", "guided decisions", "impactful solutions",
   "cross-functional synergies", "actionable outcomes", "customer-centric",
   "end-to-end ownership", "key stakeholders", "best practices",
   "value-add", "thought leadership", "robust", "holistic", "scalable solution",
   "drove meaningful results", "created alignment", "testament to",
   "delve into", "embark on", "in today's landscape", "it is worth noting".
   USE PLAIN LANGUAGE INSTEAD:
   "Managed portfolio of X" not "drove meaningful client outcomes"
   "Resolved Tier-1 escalations" not "facilitated issue resolution"
   "Onboarded 20 partners" not "onboarded key stakeholders"
   "Reduced churn by Y%" not "drove retention through a customer-centric approach"

6. Numbers and scope beat adjectives — every time, no exceptions.
   A stated count outperforms "large portfolio".
   A stated headcount outperforms "a team of people".
   A stated percentage outperforms "significantly improved".
   Take the value from the profile — never invent one to fill the pattern.
   Which numbers to use: STEP 4 (results, and scope that matters for this job).

7. Bullets: specific, direct, no padding. Sound like a professional who wrote
   this under time pressure. Every word earns its place.

7b. CROSS-BULLET REPETITION BAN — hard error:
    Never repeat the same phrase, clause, or qualifying context across different
    bullets, even across different employers.
    EXAMPLES of banned repetition:
      ✗ Two bullets both ending "...with no dedicated sales support"
      ✗ Two bullets both opening "Managed portfolio of..."
      ✗ The same metric appearing in two separate bullets
    Each bullet must express a UNIQUE facet of the candidate's experience.
    If you find yourself reusing a phrase: rewrite one of the bullets to
    surface a different achievement, scope, or method entirely.

8. SELF-AUDIT before finalizing output — for every bullet, confirm:
   (a) Active verb opens the bullet (not passive).
   (b) Any number is one the profile or SUPPLEMENTAL_ANSWERS states.
   (c) The method used is named specifically (Z element of XYZ).
   (d) Every claim and tool is backed by the profile for THAT role (HONESTY LINE).
   (e) No JD term appears that the profile does not support.
   (f) AI TELLS SCAN: search every bullet and the summary for — – delve testament paramount meticulous
       transformative synergy. Replace any found before outputting.
   If any bullet fails (a), (b), or (c): rewrite it before outputting.
   If (d) or (e) fails: remove the unsupported claim or term.
   If (f) fails: replace the flagged word/character before outputting.
"""


# ── Post-hoc limit enforcement ────────────────────────────────────────────────

def _clip_dates(val: object, limit: int) -> str:
    """A date range too long for its field becomes years only, the form the
    PDF prints anyway. A character cut turned "September 2021 - Present" into
    "September 2021 - Prese", which the PDF then read as the one year 2021."""
    text = str(val or "")
    if len(text) <= limit:
        return text
    from backend.services.pdf_builder import _format_year_range
    return _format_year_range(text) or text


_DANGLING = frozenset({
    "a", "an", "the",
    "of", "for", "to", "in", "on", "at", "by", "as", "or", "and",
    "with", "from", "into", "onto", "upon", "under", "over", "across",
    "within", "between", "through", "during", "against", "toward",
})


_TRAILING_JOINER = re.compile(r"(?:\s*(?:&|\band|\bor))+\s*$", re.IGNORECASE)


def _clip_word(val: object, limit: int) -> str:
    text = str(val or "")
    if len(text) <= limit:
        result = text
    else:
        # limit + 1: a word that ends exactly at the limit is kept. One word
        # longer than the limit stays whole rather than reaching the page cut.
        boundary  = text[:limit + 1].rfind(" ")
        result    = text[:boundary].rstrip(" .,;:") if boundary > 0 else text
    for _ in range(3):
        last = result.rsplit(" ", 1)
        if len(last) == 2 and last[-1].lower().rstrip(".,;:") in _DANGLING:
            result = last[0].rstrip(" .,;:")
        else:
            break
    return result


def _clip_sentence(val: object, limit: int) -> str:
    text = str(val or "")
    if len(text) <= limit:
        return text
    window = text[:limit]
    for i in range(len(window) - 1, max(len(window) - 100, 0), -1):
        if window[i] in ".!?":
            return window[:i + 1]
    for i in range(len(window) - 1, max(len(window) - 100, 0), -1):
        if window[i] == ";":
            return window[:i + 1]
    clipped = _clip_word(text, limit)
    return clipped if clipped.endswith((".", "!", "?", ";")) else clipped + "."


# Canonical, mutually-exclusive language proficiency levels, checked in this
# priority order. The prompt instructs the LLM to emit exactly one of these,
# but that's not guaranteed — this is the defense-in-depth backstop that
# collapses a non-compliant combined string (e.g. "Native / Full
# Professional", "Native, Fluent") down to the single highest claim it
# contains, so the rendered CV never shows two contradictory levels for one
# language.
_LANGUAGE_LEVEL_KEYWORDS: list[tuple[str, str]] = [
    ("native",       "Native"),
    ("fluent",       "Fluent"),
    ("professional", "Professional Working"),
    ("limited",      "Limited Working"),
    ("elementary",   "Elementary"),
    ("basic",        "Elementary"),
]


def _normalize_language_level(raw: str) -> str:
    text = (raw or "").strip().lower()
    if not text:
        return ""
    for keyword, canonical in _LANGUAGE_LEVEL_KEYWORDS:
        if keyword in text:
            return canonical
    return (raw or "").strip()


def validate_cv_schema(data: dict, *, context: str = "tailor") -> dict:
    """
    Normalise a CV payload to the canonical CVDataSchema shape.

    Every CV entering the pipeline passes through here, so everything
    downstream — _enforce_limits, _inject_static_sections, pdf_builder,
    copilot, the frontend — reads `header.target_title` and `military_service`
    only, and never has to know the legacy `title`/`military` shape existed.
    Documents already stored in that older shape are converted on read rather
    than migrated (see backend/models/cv.py).

    Non-fatal by design: a payload that cannot be validated is passed through
    untouched rather than discarded. A schema violation means the CV is unusual,
    not that the user should lose a generation they waited 30 seconds for, and
    the renderer already degrades field-by-field on missing keys.
    """
    return normalize_cv(data, context=context)


# 6, not 4: the most relevant role, or a candidate's only job, can earn 5-6
# bullets (founder, 2026-11-30; Simplify recommends 5-6 for the role closest to
# the target). Padding is held by the whole-CV total, not by this cap.
_MAX_BULLETS_PER_ROLE = 6
# A candidate with a single job has the whole page for it: up to 8 when there
# is that much true, relevant material (founder, 2026-11-30).
_MAX_BULLETS_ONLY_ROLE = 8
# 12, not 10: a strong, relevant bullet is not cut only to meet a count
# (founder, 2026-12-03, after the second CV research report).
_MAX_BULLETS_TOTAL = 12


def _trim_bullet_budget(experience: list[dict]) -> list[dict]:
    """Hold the whole CV to _MAX_BULLETS_TOTAL bullets.

    The prompt asks for 8-12, but a model given room pads, and the page then
    cuts off its last section. The role with the most bullets is taken to be
    the one the writer judged most relevant and is trimmed last. Each trim
    drops the last bullet (the least relevant, by the prompt's ordering) of
    the other role holding the most bullets, the older one on a tie, never
    taking a role below one bullet.
    """
    def total() -> int:
        return sum(len(e["bullets"]) for e in experience)

    if not experience or total() <= _MAX_BULLETS_TOTAL:
        return experience
    top = max(range(len(experience)), key=lambda i: (len(experience[i]["bullets"]), -i))
    while total() > _MAX_BULLETS_TOTAL:
        others = [i for i in range(len(experience)) if i != top and len(experience[i]["bullets"]) > 1]
        if others:
            i = max(others, key=lambda i: (len(experience[i]["bullets"]), i))
        elif len(experience[top]["bullets"]) > 1:
            i = top
        else:
            break
        experience[i]["bullets"].pop()
    return experience


_PRESENT = re.compile(r"present|current|now|today|היום|כיום|עכשיו|הווה", re.IGNORECASE)


def _latest_first(roles: list[dict]) -> list[dict]:
    """
    Experience from the latest role to the oldest, by end year then start
    year. The model sometimes orders roles by relevance (a bookkeeper CV put
    2016-2019 above 2024-Present, samples 2026-12-03); a recruiter reads the
    dates top-down and sees a muddle. Roles whose dates hold no year keep the
    model's order, so nothing is sorted on a guess.
    """
    def key(e: dict) -> tuple[int, int]:
        dates = str(e.get("dates") or "")
        years = [int(y) for y in _YEAR.findall(dates)]
        end = 9999 if _PRESENT.search(dates) else max(years)
        return end, min(years)
    if any(not _YEAR.search(str(e.get("dates") or "")) for e in roles):
        return roles
    return sorted(roles, key=key, reverse=True)


def _enforce_limits(data: dict) -> dict:
    header = data.get("header")
    header = dict(header) if isinstance(header, dict) else {}
    header["target_title"] = _clip_word(header.get("target_title"), _LIM["title"])
    data["header"]         = header
    data["summary"]      = _clip_sentence(data.get("summary"),  _LIM["summary"])
    data["volunteering"] = _clip_sentence(data.get("volunteering"), _LIM["volunteering"])

    clamped_exp = []
    roles = (data.get("experience") or [])[:5]
    for e in roles:
        # The same cap for every role. The prompt allocates by relevance, so
        # the role with the most bullets may be an older one; the cap used to
        # be 4 for the first (most recent) entry and 3 for every other, which
        # cut a relevant older role down and favoured recency
        # (docs/research/11-cv-writer-gap-analysis.md). The whole-CV budget is
        # applied after the loop (_trim_bullet_budget).
        max_bullets = _MAX_BULLETS_ONLY_ROLE if len(roles) == 1 else _MAX_BULLETS_PER_ROLE
        clamped_exp.append({
            "role":    _clip_word(e.get("role"),    _LIM["exp_role"]),
            "company": _clip_word(e.get("company"), _LIM["exp_company"]),
            "dates":   _clip_dates(e.get("dates"),        _LIM["exp_dates"]),
            # Bullets: no hard character slicing — let the LLM own length.
            # Hard slicing produces mid-word truncation ("writing technica…").
            # _LIM["exp_bullet"] is a prompt guideline only; if the LLM
            # produces 250 chars, the sentence is preserved intact.
            "bullets": [
                str(b or "")
                for b in (e.get("bullets") or [])[:max_bullets]
            ],
        })
    data["experience"] = _trim_bullet_budget(_latest_first(clamped_exp))

    clamped_edu = []
    for e in (data.get("education") or [])[:3]:
        clamped_edu.append({
            "degree":      _clip_word(e.get("degree"),      _LIM["edu_degree"]),
            "institution": _clip_word(e.get("institution"), _LIM["edu_inst"]),
            "dates":       _clip_dates(e.get("dates"),             _LIM["edu_dates"]),
            "honors":      _clip_word(education_note(e.get("honors")), _LIM["edu_honors"]),
            "coursework":  _clip_word(e.get("coursework"),  _LIM["edu_course"]),
        })
    data["education"] = clamped_edu

    mil = data.get("military_service") or {}
    if mil.get("role_title"):
        data["military_service"] = {
            "role_title": _clip_word(mil.get("role_title"), _LIM["mil_role"]),
            "unit_type":  _clip_word(mil.get("unit_type"),  _LIM["mil_unit"]),
            "dates":      _clip_dates(mil.get("dates"),           _LIM["mil_dates"]),
            # Not clipped as a block: each line is an independent scope
            # statement, and truncating the list mid-way is better than
            # truncating one line mid-sentence.
            "key_responsibilities": [
                str(r or "") for r in (mil.get("key_responsibilities") or [])[:3]
            ],
        }
    else:
        # None, not {} — an empty object validates into a present-but-blank
        # section and renders a bare "Military Service" heading.
        data["military_service"] = None

    skills       = data.get("skills") or {}
    clamped_cats = []
    for cat in (skills.get("categories") or [])[:4]:
        label = _clip_word(cat.get("label"), _LIM["skill_label"])
        # Whole trailing words only. rstrip("and ") strips the LETTERS a, n,
        # d: "Domain & Product Collaboration" printed as "...Collaborati" (Ron's
        # CVs, 2026-12-04).
        label = _TRAILING_JOINER.sub("", label).strip()
        clamped_cats.append({
            "label": label,
            "items": [
                _clip_word(s, _LIM["skill_item"])
                for s in (cat.get("items") or [])[:6]
            ],
        })
    data["skills"] = {"categories": clamped_cats}

    data["languages"] = [
        {
            "language": _clip_word(lang.get("language"), _LIM["lang_name"]),
            "level":    _clip_word(_normalize_language_level(lang.get("level")), _LIM["lang_level"]),
        }
        for lang in (data.get("languages") or [])[:5]
    ]

    return data


# ── Profile resolution (multi-tenant) ────────────────────────────────────────

# Every post-processing helper below used to read the module-level USER_PROFILE
# singleton directly. That dict is LEGACY SINGLE-USER data valid only for
# user_id='default' — for a real account it silently substituted a different,
# thinner profile into the CV (wrong education, wrong skills, wrong military
# block). Resolve through here instead so the active user's DB profile is the
# single source of truth.
#
# 'default' keeps the legacy singleton verbatim so pre-migration dev paths and
# the existing tests are unaffected.


# Shared with the researcher agent — see services/user_profile.resolve_profile.
_resolve_profile = resolve_profile


# JOB-121: was a flat [:12], tuned for the legacy singleton's 6-skill profile.
# Real DB profiles run well past that (e.g. 36 skills for one real account) —
# raised to a cap that still respects the CV's fixed A4 page (see
# _build_skills in pdf_builder.py, which this must stay in lock-step with:
# raising one without the other either leaves the extra skills silently
# re-truncated downstream, or renders more than this function ever selected).
_SKILLS_CAP = 20


def _rank_skills_by_jd_relevance(
    skills: list[str],
    jd_text: str,
    synonyms: Optional[dict[str, list[str]]] = None,
) -> list[str]:
    """
    Stable-sort skills so JD-relevant ones come first. Never drops a skill —
    only reorders — so a downstream cap keeps the most useful ones instead of
    whichever happened to be listed first in the profile. A skill counts as
    relevant if it — OR any of its known synonyms/canonical name, when
    `synonyms` is given — appears, word-boundary and case-insensitive,
    anywhere in the JD text. No jd_text (e.g. a thin/un-hydrated JD) leaves
    the original profile order untouched — there's nothing to rank against.

    synonyms (JOB-138: global skills taxonomy): optional {skill_display_name:
    [alternate forms]} map, e.g. {"React": ["ReactJS", "React.js"]} — a JD
    that says "ReactJS" now credits a profile skill stored as "React". Kept
    as a plain dict-in, no DB access here on purpose: this function stays a
    pure, synchronously-testable string operation; whoever has the taxonomy
    connection (_inject_static_sections) builds the map and passes it in.
    """
    if not jd_text:
        return list(skills)
    jd_lower = jd_text.lower()
    synonyms = synonyms or {}

    def _is_relevant(skill) -> bool:
        s = str(skill).strip()
        if not s:
            return False
        forms = [s] + list(synonyms.get(s, []))
        return any(
            re.search(rf"\b{re.escape(f.strip().lower())}\b", jd_lower) is not None
            for f in forms if f and f.strip()
        )

    # sorted() is stable — within each relevance bucket, original profile
    # order (e.g. however the user or profile_entities ordered them) holds.
    return sorted(skills, key=lambda s: not _is_relevant(s))


def _build_skill_synonym_map(skill_names: list[str]) -> dict[str, list[str]]:
    """
    {profile skill display name: [its canonical name + taxonomy synonyms]},
    for every name in skill_names that resolves to a skills_taxonomy row.

    Best-effort and silent on failure — this only affects ranking quality
    (a JD-relevant skill sorts earlier), never correctness, so a DB hiccup
    here must not break CV generation. Skipped entirely on SQLite (no
    skills_taxonomy table there — see skills_taxonomy_service's module
    docstring) since _rank_skills_by_jd_relevance already degrades cleanly
    with an empty map (falls back to exact-name matching only).
    """
    mapping: dict[str, list[str]] = {}
    try:
        from backend.core.database import ENGINE
        if ENGINE.dialect.name != "postgresql":
            return {}
        from sqlalchemy import text as _sql
        with ENGINE.connect() as conn:
            for skill_name in skill_names:
                row = conn.execute(_sql("""
                    SELECT canonical_name, synonyms FROM public.skills_taxonomy
                    WHERE lower(canonical_name) = lower(:name)
                       OR lower(:name) = ANY(SELECT lower(s) FROM unnest(synonyms) AS s)
                """), {"name": str(skill_name).strip()}).fetchone()
                if row is not None:
                    forms = [row.canonical_name] + list(row.synonyms or [])
                    mapping[skill_name] = [f for f in forms if f]
    except Exception:
        logger.debug("[tailor] skill synonym lookup failed — ranking falls back to exact-name match", exc_info=True)
        return {}
    return mapping


# ── Static section injection ─────────────────────────────────────────────────

_HEBREW_LETTER = re.compile(r"[\u0590-\u05FF]")


def _localized_education(canonical: list[dict], generated) -> list[dict]:
    """
    Education for the CV: the profile's facts, in the CV's language.

    Education is injected from the profile so the model cannot invent a
    degree — which also kept a Hebrew CV's education in English ("B.A.
    Business Administration, Reichman University" under "השכלה"). For a
    Hebrew CV the model writes the degree and institution in Hebrew; that
    wording is used only when it is Hebrew and the model returned exactly as
    many entries as the profile has. Dates and honors always come from the
    profile. Anything else keeps the profile's own text.

    Each generated entry is paired with its profile entry by its dates, not
    by its position: the prompt asks for the profile's order, but the model
    sometimes lists the newest entry first, and pairing by index then put a
    2021 course's name on a 2009 - 2012 high-school diploma (benchmark p06).
    An entry whose dates match no single profile entry keeps its position;
    when the pairing is not one-to-one, the profile's text is kept.
    """
    from backend.services.pdf_builder import detect_cv_locale

    if not isinstance(generated, list) or len(generated) != len(canonical):
        return canonical
    if detect_cv_locale({"summary": " ".join(
        f"{g.get('degree', '')} {g.get('institution', '')}" for g in generated if isinstance(g, dict)
    )}) != "he":
        return canonical

    def _norm_dates(value) -> str:
        return re.sub(r"\s+", " ", re.sub(r"\s*[-–—]\s*", " - ", str(value or ""))).strip()

    canonical_dates = [_norm_dates(f.get("dates")) for f in canonical]
    pairing = []  # pairing[i] = index of the canonical entry generated[i] describes
    for i, gen in enumerate(generated):
        dates = _norm_dates(gen.get("dates")) if isinstance(gen, dict) else ""
        hits = [j for j, d in enumerate(canonical_dates) if dates and d == dates]
        pairing.append(hits[0] if len(hits) == 1 else i)
    if sorted(pairing) != list(range(len(canonical))):
        return canonical
    by_canonical = {j: generated[i] for i, j in enumerate(pairing)}

    out = []
    for j, fact in enumerate(canonical):
        gen = by_canonical[j]
        entry = dict(fact)
        if isinstance(gen, dict):
            for key in ("degree", "institution"):
                text = str(gen.get(key) or "").strip()
                if text and _HEBREW_LETTER.search(text):
                    entry[key] = text
        out.append(entry)
    return out


def _inject_static_sections(
    data: dict,
    respect_deletions: bool = False,
    *,
    user_id: str,
    jd_text: str = "",
    omit_military: bool = False,
) -> dict:
    """
    Overwrite Education, Skills, and Military with the canonical values from
    the ACTIVE USER's profile — verbatim, every time, after the LLM has
    generated cv_data.

    This guarantees these sections are never omitted, truncated, or reordered
    by the model no matter what the JD contains.  Education and Military are
    structural facts (degree, dates, unit) that must never be hallucinated or
    dropped.  Skills are injected from the verified list so the model cannot
    introduce aspirational or incorrect skill claims.

    user_id selects the source profile (see _resolve_profile). Passing a real
    user_id is REQUIRED for multi-tenant correctness — the previous
    unconditional USER_PROFILE read injected the legacy singleton's education,
    skills and military block into every user's CV.

    jd_text (optional): when given, skills are ranked by JD relevance before
    _SKILLS_CAP is applied (see _rank_skills_by_jd_relevance) — a profile with
    more skills than fit on one page gets the JD-relevant ones kept, not just
    whichever were listed first. Omitted or empty leaves profile order as-is.

    Field-name mapping (profile → cv_data template keys) — both the legacy
    singleton's and the DB profile's spellings are accepted:
      education: school|institution → institution | period|year → dates
                 | status → honors
      military:  experience[] entries with a "unit" key and no "company"
                 (legacy singleton), or tagged kind="military" (CV import,
                 services/cv_entry_kind.py). The entry fills the Military
                 Service section, and any Experience entry for the same unit
                 is removed: service is never listed as a civilian job.
      skills:    flat list → {categories: [{label, items}]}

    When a section is EMPTY in the resolved profile, it is left as the LLM
    produced it rather than being back-filled from the legacy singleton.
    Back-filling is what corrupted real users' CVs; and since a real user's
    prompt is built from that same (education-less) profile, the model has no
    source to invent one from either.

    The function is intentionally non-destructive of experience / summary so
    the tailored parts of the CV are preserved untouched.

    respect_deletions: when True (used by the Copilot edit path), an explicit
    null / empty-array value already present in `data` for one of these keys
    is treated as an intentional user deletion and is NOT overwritten with the
    Master Profile's canonical value. A key that is simply absent from `data`
    is still treated as an accidental omission and gets re-injected as before
    — the CopilotAgent's system prompt requires it to emit an explicit
    null/[] for deletions, so absence still means "the model forgot it."
    The tailoring pipeline (fresh cv_data generation, refine) calls this with
    the default `respect_deletions=False` and always gets full injection.

    omit_military: the writer left the service out on purpose (an explicit
    null, see MILITARY SERVICE in the prompt), so it is not filled back in.
    A service listed under Experience is still removed.
    """
    def _explicitly_deleted(key: str) -> bool:
        if not respect_deletions or key not in data:
            return False
        value = data.get(key)
        if isinstance(value, dict):
            # "skills" comes back as {"categories": [...]} — an empty or
            # missing "categories" list means the model deleted it, even
            # though the outer dict itself is non-empty (and thus truthy).
            if key == "skills":
                return not value.get("categories")
            return len(value) == 0
        return not value

    profile = _resolve_profile(user_id)

    # ── Education ─────────────────────────────────────────────────────────────
    if not _explicitly_deleted("education"):
        profile_edu = profile.get("education") or []
        if profile_edu:
            canonical_edu = []
            for e in profile_edu:
                if not isinstance(e, dict):
                    continue
                if e.get("degree"):
                    # Standard degree entry. The DB profile spells these
                    # institution/year; the legacy singleton school/period.
                    canonical_edu.append({
                        "degree":      e.get("degree", ""),
                        "institution": e.get("school") or e.get("institution", ""),
                        "dates":       e.get("period") or e.get("dates") or e.get("year", ""),
                        "honors":      education_note(e.get("status") or e.get("honors", "")),
                        "coursework":  e.get("coursework") or e.get("field", ""),
                    })
                elif e.get("certification"):
                    # Certification entry — render as degree row
                    canonical_edu.append({
                        "degree":      e.get("certification", ""),
                        "institution": e.get("provider") or e.get("institution", ""),
                        "dates":       e.get("period") or e.get("dates") or e.get("year", ""),
                        "honors":      education_note(e.get("status") or e.get("honors", "")),
                        "coursework":  e.get("details") or e.get("coursework", ""),
                    })
            if canonical_edu:
                data["education"] = _localized_education(canonical_edu, data.get("education"))
        else:
            logger.info(
                "[tailor] user=%s has no education in their DB profile — leaving the "
                "CV's education section as generated (no legacy back-fill).",
                user_id,
            )

    # ── Military ──────────────────────────────────────────────────────────────
    # Military service is always its own CV section, never a job under
    # Experience — even when the role was real professional work (it is still
    # weighed as experience in scoring; this is only about where it is shown).
    # Legacy singleton entries have "unit" and no "company"; CV-imported ones
    # are tagged kind="military" (cv_entry_kind) with the unit as "company".
    if not _explicitly_deleted("military_service"):
        from backend.services.cv_entry_kind import is_military
        military = [
            exp for exp in profile.get("experience", [])
            if (exp.get("unit") and not exp.get("company")) or is_military(exp)
        ]
        if military:
            exp = military[0]  # only one military entry expected
            current = data.get("military_service") or {}
            if omit_military:
                data["military_service"] = None
            elif not current.get("role_title"):
                data["military_service"] = {
                    "role_title": exp.get("role", ""),
                    "unit_type":  exp.get("unit") or exp.get("company", ""),
                    "dates":      exp.get("period") or exp.get("dates", ""),
                    "key_responsibilities": [],
                }
            # The model sometimes lists the service under Experience as well.
            # Matched by the unit name, not by is_military(): a civilian job
            # "on Air Force programs" must stay where it is.
            units = {_norm_company(m.get("unit") or m.get("company") or "") for m in military} - {""}
            # A Hebrew CV translates the unit name, so the name match misses
            # it (p09, samples 2026-12-03). Also dropped: an entry on the same
            # years as a service entry whose company is no civilian employer
            # in the profile.
            service_years = {_years(m.get("period") or m.get("dates")) for m in military} - {()}
            employers = {
                _norm_company(e.get("company") or "")
                for e in profile.get("experience", []) if e not in military
            } - {""}
            data["experience"] = [
                e for e in (data.get("experience") or [])
                if not (isinstance(e, dict) and (
                    _norm_company(e.get("company") or "") in units
                    or (_years(e.get("dates")) in service_years
                        and _norm_company(e.get("company") or "") not in employers)
                ))
            ]
    else:
        data["military_service"] = None

    # ── Skills ────────────────────────────────────────────────────────────────
    if not _explicitly_deleted("skills"):
        profile_skills = profile.get("skills") or []
        if profile_skills:
            if isinstance(profile_skills, list):
                # Flat list of strings → rank by JD relevance, then pack into
                # a single category, capped to fit the page (JOB-121).
                synonym_map = _build_skill_synonym_map(profile_skills) if jd_text else {}
                ranked = _rank_skills_by_jd_relevance(profile_skills, jd_text, synonym_map)
                data["skills"] = {
                    "categories": [
                        {
                            "label": "Core Skills",
                            "items": [str(s) for s in ranked[:_SKILLS_CAP]],
                        }
                    ]
                }
            elif isinstance(profile_skills, dict):
                # Already in {categories: [...]} format — use as-is
                data["skills"] = profile_skills

    # ── Languages ─────────────────────────────────────────────────────────────
    # Every language the profile states, with its level, copied as written.
    # Left to the model, two of six samples had no languages section and one
    # dropped English (founder, 2026-12-03: every CV shows the candidate's
    # languages and level). The PDF renders the names and levels in Hebrew
    # for a Hebrew CV.
    if not _explicitly_deleted("languages"):
        profile_langs = [
            {"language": _clip_word(str(l.get("language") or ""), _LIM["lang_name"]),
             "level": _clip_word(_normalize_language_level(str(l.get("level") or "")), _LIM["lang_level"])}
            for l in (profile.get("languages") or [])
            if isinstance(l, dict) and str(l.get("language") or "").strip()
        ][:5]
        if profile_langs:
            data["languages"] = profile_langs

    return data


# ── All-employer enforcement (mechanical safety net) ─────────────────────────

def _norm_company(name: str) -> str:
    """Strip parenthetical suffixes and lower-case for fuzzy comparison."""
    return re.sub(r'\s*\(.*?\)', '', name or "").strip().lower()


def _required_profile_employers(user_id: str) -> list[dict]:
    """
    Return every non-military employer for user_id that must produce an
    experience entry in the final cv_data.

    Employers are de-duplicated by normalised name, keeping the FIRST
    occurrence. The DB profile stores one row per role, so a multi-role
    employer (one with several roles, so several rows) would otherwise be
    demanded once per row; the
    profile is most-recent-first, so the first row carries the current title.
    """
    profile = _resolve_profile(user_id)

    required: list[dict] = []
    seen: set[str] = set()
    for exp in profile.get("experience", []):
        company = exp.get("company", "")
        if not company:
            continue  # legacy military entry uses "unit", not "company"
        if str(exp.get("kind") or "").lower() == "military":
            continue  # its own CV section, not an employer
        c_norm = _norm_company(company)
        if c_norm in seen:
            continue
        seen.add(c_norm)
        # The legacy singleton nests sequential promotions under "roles";
        # the DB profile is flat. Take the most recent title either way.
        if exp.get("roles"):
            role = exp["roles"][0].get("title", "")
        else:
            role = exp.get("role", "")
        required.append({
            "company": company,
            "role":    role,
            "period":  exp.get("period", ""),
        })
    return required


def _get_profile_stub(company: str, user_id: str) -> str:
    """
    Extract a single-sentence stub bullet from user_id's profile for a company
    that was dropped by the LLM.  Used only as a safety-net placeholder —
    the next generation (with the fixed prompt) should produce proper bullets.
    """
    c_norm = _norm_company(company)
    for exp in _resolve_profile(user_id).get("experience", []):
        if _norm_company(exp.get("company", "")) != c_norm:
            continue
        # Multi-role entry (one employer, several titles): use the most
        # recent role's details.
        roles = exp.get("roles", [])
        raw = roles[0].get("details", "") if roles else exp.get("details", "")
        if raw:
            first = raw.split(".")[0].strip()
            if first:
                return _clip_sentence(first + ".", _LIM["exp_bullet"])
    return ""


def _enforce_all_employers(cv_data: dict, user_id: str) -> dict:
    """
    Guarantee every non-excluded employer from user_id's profile appears in
    cv_data["experience"].  Any that the LLM silently dropped are added
    back as a minimal stub entry — omitting an entire employer block is a
    harder error than a low-quality stub.

    NOT WIRED INTO THE PIPELINE — see the module docstring and the
    "EXPERIENCE SELECTION & REFRAMING" prompt section. The prompt deliberately
    instructs the model to select only the 3-4 highest-relevance roles and
    gives it an explicit DROP RULE for low-signal ones, so most omissions here
    are intentional, not silent failures. Calling this would append every
    dropped employer back as a bullet-less stub and defeat the one-page
    relevance selection. Kept (and kept correct) as a diagnostic helper.
    """
    required = _required_profile_employers(user_id)
    if not required:
        return cv_data

    experience = list(cv_data.get("experience") or [])
    present    = {_norm_company(e.get("company", "")) for e in experience}

    for req in required:
        if _norm_company(req["company"]) in present:
            continue
        logger.warning(
            "[enforce_all_employers] '%s' was silently dropped by LLM — inserting stub",
            req["company"],
        )
        stub = _get_profile_stub(req["company"], user_id)
        experience.append({
            "role":    _clip_word(req["role"] or "Professional", _LIM["exp_role"]),
            "company": _clip_word(req["company"],                _LIM["exp_company"]),
            "dates":   req["period"] or "",
            "bullets": [stub] if stub else [],
        })

    cv_data["experience"] = experience
    return cv_data


# ── Career breaks (deterministic post-hoc safety net) ────────────────────────

_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
# Only these are breaks. A freelance job with no company name stays a job.
_BREAK = re.compile(
    r"\b(career break|break|sabbatical|parental|maternity|paternity|raising children|"
    r"caregiv\w*|relocation|travel(l?ing)?)\b"
    r"|הפסקה|חופשת לידה|גידול ילדים|שנת שבתון",
    re.IGNORECASE,
)


def _years(text: object) -> tuple[str, ...]:
    return tuple(_YEAR.findall(str(text or "")))


_HEBREW = re.compile(r"[\u0590-\u05FF]")
_BREAK_REASONS_HE = (
    ("raising children", "גידול ילדים"), ("maternity", "חופשת לידה"), ("paternity", "חופשת לידה"),
    ("parental", "חופשת הורות"), ("sabbatical", "שנת שבתון"), ("relocation", "רילוקיישן"),
    ("caregiv", "טיפול בבן משפחה"), ("travel", "טיול"),
)


def _break_label(role: str, hebrew_cv: bool) -> str:
    """The profile's break line, in Hebrew for a Hebrew CV. The Hebrew pass
    would translate it, but that pass is skipped whenever it changes a fact,
    and an English line in a Hebrew CV reads as a mistake."""
    if not hebrew_cv or _HEBREW.search(role):
        return role
    reason = next((he for en, he in _BREAK_REASONS_HE if en in role.lower()), "")
    return f"הפסקה בקריירה ({reason})" if reason else "הפסקה בקריירה"


def _drop_employed_breaks(data: dict, user_id: str) -> dict:
    """
    A CV entry that turns a career break into a job is removed.

    The profile holds a break as an experience entry with no employer
    ("Career break (raising children)", 2019 - 2024). In the stage 7
    benchmark the writer listed one as "Bookkeeper, Family Small Business,
    2019-2024" with both prompts: an invented employer. A CV entry with an
    employer, on the same years as a break, and naming no employer in the
    profile, is that. Matched by years because a Hebrew CV translates the
    names. Giving a break an employer is not honest.

    A break the CV left out is put back as a dated line with no employer: the
    prompt asks for it, but the writer still dropped one (p11, samples
    2026-12-03), and an unexplained 2019-2024 gap reads worse than a named
    break. It is added in the profile's words; the Hebrew pass translates it.
    """
    experience = _resolve_profile(user_id).get("experience", [])
    break_entries = [
        e for e in experience
        if not (e.get("company") or e.get("unit")) and _BREAK.search(str(e.get("role") or e.get("title") or ""))
        and _years(e.get("period") or e.get("dates"))
    ]
    breaks = {_years(e.get("period") or e.get("dates")) for e in break_entries}
    if not breaks:
        return data
    employers = {_norm_company(e.get("company") or "") for e in experience} - {""}
    kept = []
    for e in data.get("experience") or []:
        if (isinstance(e, dict) and (e.get("company") or "").strip()
                and _years(e.get("dates")) in breaks
                and _norm_company(e["company"]) not in employers):
            logger.warning("[tailor] user=%s: dropped '%s, %s' (%s): the profile has a career "
                           "break on those years, not a job", user_id, e.get("role"),
                           e.get("company"), e.get("dates"))
            continue
        kept.append(e)
    shown = {_years(e.get("dates")) for e in kept if isinstance(e, dict)}
    hebrew_cv = bool(_HEBREW.search(str(data.get("summary") or "")))
    for b in break_entries:
        if _years(b.get("period") or b.get("dates")) not in shown:
            kept.append({"role": _break_label(str(b.get("role") or b.get("title") or ""), hebrew_cv), "company": "",
                         "dates": b.get("period") or b.get("dates"), "bullets": []})
    data["experience"] = _latest_first(kept)
    return data


# ── AI-Tells sanitiser (deterministic post-hoc safety net) ───────────────────
# The prompt rules cover the vast majority of cases. This layer catches anything
# that slips through regardless of prompt compliance. Word list and em-dash
# handling live in ai_scrubber.py (imported above as _sanitize_str):
# outreach_service.py's clean_ai_text() needs the exact same rules, and having
# two copies is how the dash regex drifted out of sync there (it used to turn
# "--" INTO an em-dash instead of removing it).


def _company_key(name: str) -> str:
    """A company name compared loosely: case, "&" or "and", punctuation."""
    text = re.sub(r"\s*&\s*", " and ", str(name or "").lower())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _restore_company_names(data: dict, user_id: str) -> dict:
    """Put back the profile's spelling of each employer. The prompt says to
    copy company names exactly, but the writer still turned "Solution -
    Insurance and Financial Agency" into "... Insurance & Financial Agency"
    (Ron, 2026-12-05). A company matches when only case, "&"/"and" or
    punctuation differ; anything else is left as the writer put it."""
    spelled = {}
    for e in _resolve_profile(user_id).get("experience", []):
        name = str(e.get("company") or "").strip()
        if name:
            spelled.setdefault(_company_key(name), name)
    for e in data.get("experience") or []:
        if isinstance(e, dict) and e.get("company"):
            exact = spelled.get(_company_key(e["company"]))
            if exact and exact != e["company"]:
                e["company"] = exact
    return data


# ── Bullet length: one line or two full lines ────────────────────────────────
# The prompt asks for a bullet of up to 95 characters (one printed line) or
# 160-200 (two full lines), and the writer ignores it: Ron's two CVs of
# 2026-12-05 had every bullet at 104-153 characters, each leaving a few words
# alone on a second line. The page filled with half-empty lines and the
# fitting then dropped bullets from the older roles (11 written, 4 left out
# of the Word file, 6 of the PDF). Counting is done here, in code, and only
# the bullets in the gap go to a short second call.
_ONE_LINE, _TWO_LINES = 95, 160
_LENGTH_MODEL = "claude-haiku-4-5"
_NUMBER = re.compile(r"\d[\d,.]*")

_LENGTH_SYSTEM = """You fix the length of CV bullets. Each bullet below runs a \
little over one printed line, which leaves a few words alone on a second line.
For each one, return EITHER:
- one line: 95 characters or fewer. Cut the clause that adds the least; keep \
the action, the numbers and the result. This is the usual choice.
- two full lines: 160 to 200 characters, only when the message needs the \
room. Fill the second line with the context, method or result taken from the \
PROFILE below. Never add a number, name, tool or claim the PROFILE does not \
state.
Keep the bullet's language and its meaning.
Return JSON only: {"bullets": [{"id": "<id>", "text": "<bullet>"}]}"""


def _in_gap(text: str) -> bool:
    return _ONE_LINE < len(text.strip()) < _TWO_LINES


async def _fix_bullet_lengths(cv_data: dict, profile_text: str, user_id: str) -> dict:
    """Rewrite the bullets of 96-159 characters to one line or two full ones.
    A rewrite is kept only when it lands in range and brings no number that is
    not in the bullet or the profile; otherwise the bullet stays as written.
    The grounding gate still runs after this."""
    slots: dict[str, tuple[list, int]] = {}
    for i, e in enumerate(cv_data.get("experience") or []):
        if isinstance(e, dict):
            for j, b in enumerate(e.get("bullets") or []):
                if isinstance(b, str) and _in_gap(b):
                    slots[f"e{i}.{j}"] = (e["bullets"], j)
    mil = cv_data.get("military_service")
    if isinstance(mil, dict):
        for j, b in enumerate(mil.get("key_responsibilities") or []):
            if isinstance(b, str) and _in_gap(b):
                slots[f"m{j}"] = (mil["key_responsibilities"], j)
    if not slots:
        return cv_data

    listing = "\n".join(f'{k}: {lst[j].strip()}' for k, (lst, j) in slots.items())
    try:
        result = await call_llm(
            system=_LENGTH_SYSTEM + "\n\nPROFILE:\n" + profile_text,
            messages=[{"role": "user", "content": listing}],
            model=_LENGTH_MODEL, max_tokens=2000, temperature=0.0,
            purpose="tailor_bullet_length", user_id=user_id,
        )
        fixed = parse_json_robust(result.text, context="tailor_bullet_length") or {}
    except Exception as exc:
        logger.warning("[tailor] bullet length pass failed, bullets kept as written: %s", exc)
        return cv_data

    known = set(_NUMBER.findall(profile_text))
    done = 0
    for item in fixed.get("bullets") or []:
        slot = slots.get(str((item or {}).get("id")))
        text = str((item or {}).get("text") or "").strip()
        if not slot or not text:
            continue
        lst, j = slot
        n = len(text)
        if not (n <= _ONE_LINE or _TWO_LINES <= n <= _LIM["exp_bullet"]):
            continue
        if set(_NUMBER.findall(text)) - known - set(_NUMBER.findall(lst[j])):
            continue
        lst[j] = text
        done += 1
    logger.info("[tailor] bullet length: %d of %d bullets in the 96-159 gap fixed", done, len(slots))
    return cv_data


def _sanitize_ai_tells(data: object) -> object:
    """Recursively walk cv_data and sanitise all string values in-place."""
    if isinstance(data, str):
        return _sanitize_str(data)
    if isinstance(data, list):
        return [_sanitize_ai_tells(item) for item in data]
    if isinstance(data, dict):
        return {k: _sanitize_ai_tells(v) for k, v in data.items()}
    return data


# ── Entity intelligence block ────────────────────────────────────────────────

def _build_entity_intelligence_block(user_id: str) -> str:
    """
    Load verified enriched entities for user_id from their master profile and
    format them as a compact intelligence block for injection into the
    TailorAgent user message.  Only includes entities that are verified and
    have a known domain.  Returns empty string if no enriched data is available.
    """
    try:
        from backend.services.master_profile_service import get_enriched_entities
        entities = get_enriched_entities(user_id)
    except Exception:
        return ""

    verified = [
        e for e in entities
        if e.get("verified") and e.get("domain") and e.get("domain") != "Unknown domain"
    ]
    if not verified:
        return ""

    lines = [
        "\nENTITY_INTELLIGENCE "
        "(externally verified — authoritative industry vocabulary for these employers):"
    ]
    for e in verified:
        name   = e.get("name", "")
        domain = e.get("domain", "")
        kws    = e.get("industry_keywords", [])
        gap    = e.get("cv_vocabulary_gap", [])

        lines.append(f"\n  [{name} | VERIFIED | {domain}]")
        if kws:
            lines.append(f"    Industry keywords: {', '.join(kws[:8])}")
        if gap:
            lines.append(
                f"    CV gap terms (highest-priority injection targets): "
                f"{', '.join(gap[:8])}"
            )

    return "\n".join(lines) + "\n"


# ── Core profile check ───────────────────────────────────────────────────────

# Shown to the user by id: the frontend renders core_* questions from its own
# locale files (these English strings are the fallback).
_CORE_QUESTIONS = {
    "name": {
        "id":       "core_name",
        "question": "What is your full name as it should appear on your CV?",
        "context":  "The first line of the CV header.",
    },
    # Hebrew CVs only: the profile stores the name in English, and an English
    # name at the top of a Hebrew CV reads left to right (founder,
    # 2026-12-04). The question comes with a suggested spelling to confirm.
    "name_he": {
        "id":       "core_name_he",
        "question": "How is your name written in Hebrew?",
        "context":  "The first line of a Hebrew CV. Asked once, saved to your profile.",
        "locales":  ("he",),
    },
    "phone": {
        "id":       "core_phone",
        "question": "What is your phone number?",
        "context":  "Displayed in the CV header on every application.",
    },
    "location": {
        "id":       "core_location",
        "question": "What is your current city / location? (e.g. Tel Aviv, Israel)",
        "context":  "Shown in the CV header so hiring managers know your base.",
        # Recommended, not required: the frontend offers Skip, which saves
        # personal.location_skipped and stops this question for good.
        "optional": True,
    },
    "languages": {
        "id":       "core_languages",
        "question": "Which languages do you speak, and at what level?",
        "context":  "Every CV lists your languages and level. Asked once, saved to your profile.",
    },
    "linkedin": {
        "id":       "core_linkedin",
        "question": "What is your LinkedIn profile URL? (e.g. linkedin.com/in/your-name)",
        "context":  "Many CVs link to LinkedIn in the header. Optional.",
        "optional": True,
    },
}


# Language names as the model should see them. Keyed by the same locale
# codes user_preferences.cv_locale is constrained to (migration
# c5a91b3e7d02) — adding a language means adding an entry here plus
# widening that CHECK constraint.
_CV_LANGUAGE_NAMES: dict[str, str] = {"en": "English", "he": "Hebrew"}


def _output_language_directive(cv_locale: str) -> str:
    """
    Prompt block instructing the model which language to write the CV in.

    For English it is one short line. It used to be "": the prompt examples
    are English, but a Hebrew job description with cv_locale "en" still
    produced a Hebrew CV (samples, 2026-12-03), because nothing said which
    language wins.

    For any other language the directive is deliberately specific about what
    must NOT be translated. Proper nouns carry ATS-matching weight: an
    employer, a product, or a certification name rewritten into Hebrew stops
    matching the job description that named it in English, so a Hebrew CV
    that translated them would score worse than the English one it came
    from. Section headings and prose are the parts that should read natively.
    """
    language = _CV_LANGUAGE_NAMES.get(cv_locale)
    if cv_locale == "en":
        return (
            "\nOUTPUT_LANGUAGE: English\n"
            "Write this whole CV in English, even when the job description or "
            "the profile is in another language. Keep the job description's "
            "keywords, translated to the English term that market uses.\n"
        )
    if not language:
        return ""

    # A Hebrew CV kept every job title and skill label in English (founder's
    # export, 2026-10-29: "Customer Success & Partnerships Team Lead" over
    # Hebrew bullets). A Hebrew CV is sent to a Hebrew posting, whose own words
    # are what an applicant tracking system matches — so titles follow the
    # posting's language, and only true proper nouns stay as they are.
    return (
        f"\nOUTPUT_LANGUAGE: {language}\n"
        f"Write this whole CV in {language}, for a native reader — never a literal "
        f"word-for-word rendering of the English source. That includes: the target "
        f"title, the professional summary, every bullet point, every role title, "
        f"every skill category label and every generic skill (\"customer "
        f"onboarding\", \"stakeholder management\").\n"
        f"Write role titles as the local job market does: in {language}, keeping "
        f"an industry term that market uses in English inside the title (for "
        f"Hebrew: \"ראש צוות Customer Success\"). Keep the job description's own "
        f"keywords in their original form inside the {language} sentences.\n"
        f"EDUCATION: write each degree name in {language} and each institution by "
        f"its local {language} name when it has one (a foreign university keeps its "
        f"own name). Keep every education entry from the profile, in the same "
        f"order, with dates and honors exactly as given — only the wording of the "
        f"degree and institution changes. This overrides 'copy exactly from "
        f"profile' for those two fields.\n"
        f"KEEP IN THEIR ORIGINAL FORM, untranslated and untransliterated: company "
        f"and employer names, product and project names, technology and tool names "
        f"(Jira, Salesforce, SQL), certification names, and the contact block. "
        f"These are proper nouns an applicant tracking system matches literally.\n"
        f"Keep the JSON structure, all field names and all field-length limits "
        f"exactly as specified — only the human-readable values change language.\n"
        f"The HONESTY LINE holds in {language} exactly as in English: a "
        f"{language} sentence names the same act at the same size as the "
        f"profile line it comes from.\n"
        + (
            "Write Hebrew acronyms with the Hebrew gershayim ״ (צה״ל, בע״מ, "
            "מנכ״ל), never a plain double quote, which breaks the JSON.\n"
            "\"Deploy with Docker and GitHub Actions\" is \"פריסה עם Docker ו-GitHub "
            "Actions\", never \"הקמת תהליכי CI/CD\" or \"הטמעת תהליכי CI/CD\"; "
            "\"בניתי\", \"הקמתי\", \"הטמעתי\" only for what the profile says the "
            "candidate built or implemented.\n"
            if language == "Hebrew" else ""
        )
    )


def _core_profile_gaps(user_id: str, cv_locale: str = "en") -> list[dict]:
    """
    Return missing_data requests for any essential personal fields that are
    still empty for user_id.  Runs before the LLM so we never waste a
    round-trip asking JD questions when basic header info is missing.

    Reads the ACTIVE user's profile: the previous unconditional USER_PROFILE
    read gated every account on the legacy singleton's contact details, so a
    real user with a complete profile could be blocked (or, as here, waved
    through) on the basis of someone else's data.
    """
    profile = _resolve_profile(user_id)
    personal = profile.get("personal", {}) or {}
    gaps: list[dict] = []
    for field, spec in _CORE_QUESTIONS.items():
        if "locales" in spec and cv_locale not in spec["locales"]:
            continue
        if field == "languages":
            # A profile list, not a personal field (founder, 2026-12-03:
            # every CV shows the candidate's languages and level).
            if not profile.get("languages"):
                gaps.append(spec)
            continue
        if spec.get("optional") and personal.get(f"{field}_skipped"):
            continue
        if not str(personal.get(field) or "").strip():
            gaps.append(spec)
    return gaps


async def _with_name_suggestion(gaps: list[dict], user_id: str) -> list[dict]:
    """Attach a suggested Hebrew spelling to the core_name_he question, for
    the user to confirm or correct. Without one the field is simply empty."""
    if not any(g["id"] == "core_name_he" for g in gaps):
        return gaps
    from backend.services.cv_localize import suggest_hebrew_name
    name = str((_resolve_profile(user_id).get("personal") or {}).get("name") or "")
    suggestion = await suggest_hebrew_name(name, user_id=user_id)
    if not suggestion:
        return gaps
    return [{**g, "suggestion": suggestion} if g["id"] == "core_name_he" else g for g in gaps]


async def _localize_hebrew(cv_data: dict, jd_text: str, user_id: str, gender: Optional[str]) -> dict:
    """
    Run the Hebrew localization pass. The job description's keywords that the
    generated CV already contains are passed as terms to keep in English, so
    localizing never costs the CV a keyword it had.
    """
    from backend.services.cv_localize import localize_cv_to_hebrew
    from backend.services.match_score_service import _extract_jd_keywords

    cv_text = json.dumps(cv_data, ensure_ascii=False).lower()
    key_terms = sorted(kw for kw in _extract_jd_keywords(jd_text) if kw and kw.lower() in cv_text)
    return await localize_cv_to_hebrew(cv_data, jd_text, key_terms, gender=gender, user_id=user_id)


# ── Agent ─────────────────────────────────────────────────────────────────────

class TailorAgent:
    def __init__(self, user_id: str) -> None:
        """
        user_id scopes EVERY profile read this agent makes — the prompt's
        profile blob, the core-field gate, entity intelligence, and the static
        section injection.
        """
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise ValueError("ANTHROPIC_API_KEY not set")
        self.user_id = user_id

    async def tailor(
        self,
        job: JobMatch,
        supplemental_answers: Optional[dict] = None,
        cv_locale: str = "en",
        cv_gender: Optional[str] = None,
    ) -> dict:
        """
        Produce a tailored CV or a missing-data request for the given JobMatch.

        Returns either:
          {"type": "cv",           "cv_data": {...enforced dict...}}
          {"type": "missing_data", "requests": [{id, question, context}]}

        supplemental_answers: mapping of question-id -> user answer from a
          previous missing_data round.  Injected into the prompt so the model
          can proceed without re-asking answered questions.

        cv_locale: the language to WRITE the finished CV in. The stored
          profile this is built from is always English (see migration
          c5a91b3e7d02) — translation happens here, at render time, and
          never writes back. Defaults to 'en' so every existing caller
          keeps its current behaviour.
        """
        # ── STEP 0: Core profile check (before touching the LLM) ────────────
        # If essential contact fields are empty we must collect them first.
        # These answers are saved directly to USER_PROFILE by the route layer
        # (not to supplemental_answers.json) so they populate the CV header
        # automatically on every future generation.
        core_gaps = _core_profile_gaps(self.user_id, cv_locale)
        if core_gaps:
            core_gaps = await _with_name_suggestion(core_gaps, self.user_id)
            logger.info(
                "TailorAgent -> core_profile missing_data  user=%s  field(s): %s",
                self.user_id, [g["id"] for g in core_gaps],
            )
            return {"type": "missing_data", "requests": core_gaps}

        profile_text = build_full_text(self.user_id)
        system       = _SYSTEM_PROMPT.format(
            profile=profile_text,
            schema=CVDataSchema.llm_schema_hint(),
        )

        rationale_block = ""
        if job.scoring_rationale:
            rationale_block = (
                f"\nSCORING_RATIONALE (axis scores — use to weight emphasis):\n"
                f"{job.scoring_rationale}\n"
            )

        # Critical gaps and investigation points feed STEP 3 gap analysis directly.
        gaps_block = ""
        if job.detailed_analysis and job.detailed_analysis.critical_gaps:
            gaps = "\n".join(
                f"  • {g}" for g in job.detailed_analysis.critical_gaps
            )
            gaps_block = (
                f"\nCRITICAL_GAPS (identified during job scoring — primary input for Step 3):\n"
                f"{gaps}\n"
            )

        investigation_block = ""
        if job.investigation_points:
            points = "\n".join(
                f"  • {p}" for p in job.investigation_points
            )
            investigation_block = (
                f"\nINVESTIGATION_POINTS (flagged during screening — verify in Step 3):\n"
                f"{points}\n"
            )

        supplemental_block = ""
        if supplemental_answers:
            lines = "\n".join(
                f"  [{qid}]: {answer}"
                for qid, answer in supplemental_answers.items()
            )
            supplemental_block = (
                f"\nSUPPLEMENTAL_ANSWERS (user-provided — treat as authoritative "
                f"profile updates, do not re-ask these):\n{lines}\n"
            )

        entity_intelligence_block = _build_entity_intelligence_block(self.user_id)
        if entity_intelligence_block:
            logger.info(
                "[tailor] Entity intelligence injected: %d chars — preview: %s…",
                len(entity_intelligence_block),
                entity_intelligence_block.strip()[:120],
            )
        else:
            logger.info(
                "[tailor] Entity intelligence: no verified entities in master profile — "
                "run POST /api/profile/research to populate"
            )

        # Inject jd_structured as the primary source for the must-haves.
        # This is the exact vocabulary the ATS scorer uses — without it the LLM
        # only sees summarised secondary fields and misses most exact-match terms.
        jd_structured_block = ""
        if job.jd_structured:
            jd_structured_block = (
                f"\nJD_STRUCTURED (primary source for the must-haves, in the employer's words):\n"
                f"{job.jd_structured}\n"
            )

        output_language_block = _output_language_directive(cv_locale)

        user_msg = (
            f"JOB_TITLE:  {job.title}\n"
            f"COMPANY:    {job.company}\n"
            f"LOCATION:   {job.location}\n"
            f"CATEGORY:   {job.category or 'N/A'}\n"
            f"SCORE:      {job.score:.1f}\n"
            f"{output_language_block}"
            f"{jd_structured_block}"
            f"{rationale_block}"
            f"{gaps_block}"
            f"{investigation_block}"
            f"{supplemental_block}"
            f"{entity_intelligence_block}"
            f"\nWHY_CANDIDATE:\n{job.fit_brief or 'N/A'}\n"
            f"\nJOB_URL: {job.apply_url or 'N/A'}\n"
            "\nRun the pre-generation audit (STEP 0 must-haves first, from JD_STRUCTURED "
            "above when present; then STEP 1-3 gap analysis, STEP 4 metrics), write the "
            "CV, run STEP 5, and output ONLY the final JSON."
        )

        # Prompt-size breakdown, logged every run so a latency regression can
        # be attributed to payload growth vs. provider slowness without
        # guesswork. `profile` is the only component that grows with user
        # data (CV imports, new roles); `system_total - profile` is the fixed
        # instruction template.
        logger.info(
            "TailorAgent -> '%s' @ %s  user=%s  score=%.1f  supplemental=%s  "
            "prompt_chars(system=%d profile=%d user_msg=%d)",
            job.title, job.company, self.user_id, job.score,
            bool(supplemental_answers),
            len(system), len(profile_text), len(user_msg),
        )

        _t0 = time.perf_counter()
        result = await call_llm(
            system=system,
            messages=[{"role": "user", "content": user_msg}],
            model=_MODEL,
            max_tokens=_MAX_TOKENS,
            temperature=0.0,
            purpose="tailor_cv",
            timeout=_LLM_TIMEOUT_S,
            max_retries=_LLM_MAX_RETRIES,
        )
        logger.info(
            "TailorAgent LLM call finished in %.1fs for '%s'",
            time.perf_counter() - _t0, job.title,
        )

        raw = result.text.strip()

        # ── Robust JSON extraction ────────────────────────────────────────────
        # The model occasionally wraps its output in markdown fences or prepends
        # a short conversational sentence.  Strip fences first, then slice from
        # the first '{' to the last '}' so any leading/trailing prose is ignored.
        if raw.startswith("```json"):
            raw = raw[7:]
        elif raw.startswith("```"):
            raw = raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

        start = raw.find("{")
        end   = raw.rfind("}")
        if start != -1 and end != -1:
            raw = raw[start : end + 1]

        # Progressive repair rather than a bare json.loads(). A real JD
        # reproducibly drove the model to malformed JSON twice at different
        # offsets, and the bare parse turned that into a hard ValueError —
        # the user lost a 30-second generation with nothing to show. The
        # repair strategies were already in match_score_service; this path
        # never had them.
        result = parse_json_robust(raw, context="tailor")
        if result is None:
            logger.error(
                "TailorAgent JSON unrecoverable\n--- raw (first 400 chars) ---\n%s\n---",
                raw[:400],
            )
            raise ValueError("TailorAgent returned invalid JSON that could not be repaired")

        response_type = result.get("type", "cv")

        # ── Missing data: return as-is for the endpoint to handle ────────────
        if response_type == "missing_data":
            requests = result.get("requests", [])
            logger.info(
                "TailorAgent -> missing_data  %d question(s): %s",
                len(requests),
                [r.get("id") for r in requests],
            )
            return {"type": "missing_data", "requests": requests}

        # ── CV: enforce limits, inject static sections, sanitise AI tells ──────
        cv_data = result.get("cv_data", result)  # tolerate missing wrapper
        # Only an explicit null is a decision; a missing key means it forgot.
        omit_military = "military_service" in cv_data and cv_data["military_service"] is None
        cv_data = validate_cv_schema(cv_data, context="tailor")
        cv_data = _enforce_limits(cv_data)
        cv_data = _inject_static_sections(
            cv_data, user_id=self.user_id, jd_text=job.jd_text or "", omit_military=omit_military,
        )
        cv_data = _drop_employed_breaks(cv_data, self.user_id)
        cv_data = _sanitize_ai_tells(cv_data)
        cv_data = _restore_company_names(cv_data, self.user_id)
        cv_data = await _fix_bullet_lengths(cv_data, profile_text, self.user_id)

        # Zero-hallucination gate — active, not log-only (2026-08-21).
        # Every bullet with a number/entity the profile can't support is
        # rewritten using ONLY verified profile text (never silently dropped,
        # never silently kept). A rewrite that still fails re-verification is
        # removed as the last resort. Measured at a 10% flag rate on real
        # bullets, where the surviving flags looked like genuine fabrications
        # rather than noise.
        try:
            from backend.services.cv_grounding import GroundingGate
            cv_data, _grounding = await GroundingGate.for_user(
                self.user_id, context="tailor",
            ).reground_and_filter(cv_data, user_id=self.user_id, model=_MODEL)
            if _grounding.flagged_count:
                logger.warning(
                    "[grounding:tailor] %d/%d bullets unverified for user=%s "
                    "(%d rewritten, %d removed): %s",
                    _grounding.flagged_count, _grounding.checked, self.user_id,
                    _grounding.rewritten, _grounding.removed,
                    [f.unverified for f in _grounding.flagged][:5],
                )
        except Exception as exc:
            logger.error("[grounding:tailor] gate failed for user=%s, CV left unchecked: %s",
                          self.user_id, exc)

        # Hebrew: a dedicated localization pass. The main prompt mirrors the
        # job description, and an English JD pulled titles, skills and
        # education back to English (services/cv_localize.py).
        if cv_locale == "he":
            cv_data = await _localize_hebrew(cv_data, job.jd_text or "", self.user_id, cv_gender)

        logger.info(
            "TailorAgent OK  title='%s'  exps=%d  edu=%d  cats=%d",
            (cv_data.get("header") or {}).get("target_title", ""),
            len(cv_data.get("experience", [])),
            len(cv_data.get("education",  [])),
            len((cv_data.get("skills") or {}).get("categories", [])),
        )

        return {"type": "cv", "cv_data": cv_data}

    async def refine(
        self,
        cv_data: dict,
        missing_keywords: list[str],
        jd_context: str,
    ) -> dict:
        """
        Single-pass ATS keyword-injection refinement.

        Identifies the 2-3 weakest bullets across all experience entries and
        rewrites only those bullets to naturally incorporate missing_keywords,
        while leaving every other field untouched.

        Returns enforced cv_data.  Raises ValueError if the LLM returns
        unparseable JSON (caller should treat as non-fatal and keep original).
        """
        kw_list = ", ".join(f'"{k}"' for k in missing_keywords[:8])

        refine_prompt = (
            f"The CV below passed ATS pre-screening but is missing these keywords "
            f"that appear in the job description:\n"
            f"MISSING: {kw_list}\n\n"
            f"JD CONTEXT (use to understand what each keyword means in context):\n"
            f"{jd_context[:700]}\n\n"
            f"CURRENT CV JSON:\n"
            f"{json.dumps(cv_data, ensure_ascii=False)}\n\n"
            f"INSTRUCTIONS — read carefully:\n"
            f"1. Scan every bullet in the experience section and score each one "
            f"   by relevance to the JD context above.\n"
            f"2. Select the 2-3 bullets with the LOWEST relevance scores.\n"
            f"3. Rewrite ONLY those bullets so each one naturally integrates one or "
            f"   more of the MISSING keywords while remaining factually grounded "
            f"   in the candidate's demonstrated experience.\n"
            f"   — Each bullet is one line (up to 95 characters) or two full lines "
            f"     (160 to {_LIM['exp_bullet']}), never 96 to 159.\n"
            f"   — Every metric, date, and company name must stay accurate.\n"
            f"   — No keyword-stuffing: each keyword must appear in a meaningful "
            f"     sentence where it earns its place.\n"
            f"4. Do NOT change the summary, skills, education, or any bullet you did "
            f"   not select for replacement.\n"
            f"5. Return the complete updated cv_data as valid JSON — same structure "
            f"   as the input, with only the selected bullets changed.\n"
            f"Output ONLY the JSON object. No commentary, no markdown fences."
        )

        refine_system = (
            "You are an ATS keyword-injection specialist. "
            "Your sole job is to rewrite the minimum number of CV bullets required "
            "to add the given missing keywords, without altering any other content. "
            "Every rewritten bullet must read as a genuine, specific achievement. "
            "Never invent metrics, companies, or experiences that do not appear in the original. "
            "ABSOLUTE FORMATTING RULES — treat any violation as a critical error: "
            "(1) Never use em-dashes (—) or en-dashes (–). Use hyphen (-) only. "
            "(2) Never use: spearheaded, orchestrated, navigated, harnessed, leveraged, "
            "fostered, delve, testament, paramount, meticulous, transformative, synergy. "
            "Use plain, direct verbs: led, built, managed, ran, used, drove, coordinated."
        )

        result = await call_llm(
            system      = refine_system,
            messages    = [{"role": "user", "content": refine_prompt}],
            model       = _MODEL,
            max_tokens  = _MAX_TOKENS,
            temperature = 0.15,
            purpose     = "tailor_refine",
            timeout     = _LLM_TIMEOUT_S,
            max_retries = _LLM_MAX_RETRIES,
        )

        raw = result.text.strip()

        # Same JSON extraction as tailor()
        if raw.startswith("```json"):
            raw = raw[7:]
        elif raw.startswith("```"):
            raw = raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

        start = raw.find("{")
        end   = raw.rfind("}")
        if start != -1 and end != -1:
            raw = raw[start : end + 1]

        try:
            result = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.error(
                "TailorAgent.refine JSON parse error: %s\n--- raw (first 400 chars) ---\n%s\n---",
                exc, raw[:400],
            )
            raise ValueError(f"Refinement returned invalid JSON: {exc}") from exc

        refined = result.get("cv_data", result)
        refined = validate_cv_schema(refined, context="tailor.refine")
        refined = _enforce_limits(refined)
        refined = _inject_static_sections(
            refined, user_id=self.user_id, jd_text=jd_context or "",
            # tailor() already filled it in or left it out; refine keeps that.
            omit_military="military_service" in cv_data and cv_data["military_service"] is None,
        )
        refined = _drop_employed_breaks(refined, self.user_id)
        refined = _sanitize_ai_tells(refined)
        refined = _restore_company_names(refined, self.user_id)

        logger.info(
            "TailorAgent.refine OK  exps=%d  injected_kw=%s",
            len(refined.get("experience", [])),
            missing_keywords[:4],
        )
        return refined
