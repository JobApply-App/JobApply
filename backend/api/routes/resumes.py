from __future__ import annotations

import base64
import json
import logging
import re
import asyncio as _asyncio
import time
import uuid as _uuid

from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from backend.core.errors import AppError
from backend.repositories import job_repository as job_store, profile_repository
from backend.agents.resume import ResumeAgent
from backend.agents.tailor import TailorAgent, _inject_static_sections
from backend.agents.gatekeeper import RevisionGatekeeper
from backend.agents.copilot import CopilotAgent
from backend.services.pdf_builder import (
    build_pdf, PdfEngineUnavailable, TEMPLATE_REGISTRY, DEFAULT_TEMPLATE, canonical_template_id,
)

TEMPLATE_IDS = frozenset(t["id"] for t in TEMPLATE_REGISTRY)
from backend.models.cv import normalize_cv
from backend.services.user_profile import get_profile, save_user_languages, save_user_personal_field
from backend.services.match_score_service import (
    compute_match_score_async,
    _cv_experience_text,
    _is_experience_backed,
)
from backend.api.deps import (
    CurrentUser, daily_ai_spend_limit, daily_generation_limit, get_current_user, llm_rate_limit, pdf_rate_limit, standard_rate_limit,
)
from backend.services.master_profile_service import get_cached_answer, merge_answers
from backend.repositories.job_repository import (
    clear_tailored_cv, get_tailored_cv, save_tailored_cv, tailored_cv_locales,
)

logger = logging.getLogger(__name__)


def _pdf_http_error(exc: Exception, *, context: str) -> HTTPException:
    """
    Map a PDF-build failure to the response the client should actually get.

    Two genuinely different failures were previously reported identically as
    502 "Please try again shortly":

      • PdfEngineUnavailable — Chromium isn't installed in this deployment.
        Permanent. Retrying can never succeed, so telling the user to retry
        sends them into an endless loop against a wall. 503 + a message that
        says the feature is unavailable, so they stop and we get a support
        report naming the real problem.

      • anything else — a real transient render failure (timeout, OOM, a
        malformed template). 502 + retry advice, which is honest here.

    Centralised so the several call sites can't drift into telling users
    different stories about the same condition.
    """
    from backend.services.chromium_slot import QueueFull
    if isinstance(exc, QueueFull):
        # Load shedding, not a failure: the render queue is full. The client
        # shows a short countdown and retries after Retry-After.
        return AppError("pdf_busy",
            status_code=503,
            detail="We're preparing many CVs right now. Yours will start in a few seconds.",
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, PdfEngineUnavailable):
        logger.error("[%s] PDF engine unavailable — Chromium not installed: %s", context, exc)
        return AppError("pdf_unavailable",
            status_code=503,
            detail=(
                "PDF export is currently unavailable on this server. This is a "
                "configuration issue on our side, not something retrying will fix — "
                "your CV content has been saved and can still be edited."
            ),
        )
    logger.exception("[%s] PDF build failed", context)
    return AppError("pdf_failed",
        status_code=502,
        detail="PDF generation failed. Please try again shortly.",
    )


# Standard budget on every resumes route; the LLM-generation endpoints below
# additionally carry the strict llm_rate_limit.
router = APIRouter(dependencies=[Depends(standard_rate_limit)])

# Accepted MIME types and their human-readable labels
_ALLOWED_FILE_TYPES: dict[str, str] = {
    "image/jpeg":                "JPEG image",
    "image/png":                 "PNG image",
    "image/webp":                "WebP image",
    "image/gif":                 "GIF image",
    "application/pdf":           "PDF document",
    # .docx only — python-docx cannot parse legacy .doc (OLE2 format)
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word document (.docx)",
}

# application/msword is the legacy .doc format — reject with a helpful message
_LEGACY_DOC_MIME = "application/msword"

_MAX_FILE_BYTES = 10 * 1024 * 1024   # 10 MB


class MissingDataRequest(BaseModel):
    id: str
    question: str
    context: str
    optional: bool = False   # the user may skip it (e.g. core_location)


class ResumeGenerateResponse(BaseModel):
    html: str
    missing_data_requests: list[MissingDataRequest]
    job_id: str
    layout_variant: str



# get_locales() answers None when an account has no stored CV language, and
# raises when the preferences table cannot be read at all. Generation still
# has to pick a language either way, and English is the documented default —
# but "we could not find out" is worth a log line, because writing a CV in
# the wrong language spends one of the user's four daily generations.
def _stored_cv_locale(user_id: str) -> str:
    try:
        stored = profile_repository.get_locales(user_id)["cv_locale"]
    except profile_repository.LocalesUnavailable:
        logger.warning(
            "[resumes] could not read cv_locale for user=%s — defaulting to 'en'", user_id
        )
        return "en"
    return stored or "en"


@router.post("/generate", response_model=ResumeGenerateResponse, dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def generate_resume(
    job_id: str = Form(...),
    supplemental_answers_json: str = Form(default="{}"),
    reference_file: Optional[UploadFile] = File(default=None),
    user: CurrentUser = Depends(get_current_user),
):
    """
    Generate a tailored HTML resume for a job.

    - job_id: ID of a stored JobMatch.
    - supplemental_answers_json: JSON object mapping question ID → user answer.
    - reference_file: optional image (jpg/png/webp), PDF, or Word (.docx) whose
      layout the agent will analyse and mimic.
    """
    # ── Load job ──────────────────────────────────────────────────────────────
    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{job_id}' not found.")

    # ── Parse supplemental answers ────────────────────────────────────────────
    try:
        supplemental: dict[str, str] = json.loads(supplemental_answers_json)
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status_code=422, detail="supplemental_answers_json must be valid JSON.")

    # ── Optional reference file ───────────────────────────────────────────────
    ref_bytes: Optional[bytes] = None
    ref_mime:  Optional[str]   = None

    if reference_file and reference_file.filename:
        mime = (reference_file.content_type or "").lower().strip()

        # Reject legacy .doc with a clear message
        if mime == _LEGACY_DOC_MIME or reference_file.filename.lower().endswith(".doc"):
            raise AppError("legacy_doc",
                status_code=415,
                detail=(
                    "Legacy .doc format is not supported. "
                    "Please save the file as .docx (Word 2007+) or PDF and re-upload."
                ),
            )

        if mime not in _ALLOWED_FILE_TYPES:
            raise AppError("unsupported_file",
                status_code=415,
                detail=(
                    f"Unsupported file type '{mime}'. "
                    f"Allowed: {', '.join(_ALLOWED_FILE_TYPES.values())}."
                ),
            )

        raw = await reference_file.read()
        if len(raw) > _MAX_FILE_BYTES:
            raise AppError("file_too_large", status_code=413, detail="Reference file must be ≤ 10 MB.", max_mb=10)

        ref_bytes = raw
        ref_mime  = mime
        logger.info(
            "[resumes] Reference file: %s (%d bytes, %s)",
            reference_file.filename, len(raw), mime,
        )

    # ── Run agent ─────────────────────────────────────────────────────────────
    try:
        agent                          = ResumeAgent()
        html, missing_raw, layout_name = await agent.generate(
            job                  = job,
            user_id              = user.user_id,
            supplemental_answers = supplemental or None,
            reference_bytes      = ref_bytes,
            reference_mime       = ref_mime,
        )
    except Exception as exc:
        logger.exception("[resumes] ResumeAgent failed for job %s", job_id)
        raise AppError("ai_failed", status_code=502, detail="Resume generation failed. Please try again shortly.", feature="cv_generation") from exc

    missing = [
        MissingDataRequest(
            id      = item.get("id", f"q{i}"),
            question= item.get("question", ""),
            context = item.get("context", ""),
        )
        for i, item in enumerate(missing_raw)
        if isinstance(item, dict)
    ]

    return ResumeGenerateResponse(
        html                  = html,
        missing_data_requests = missing,
        job_id                = job_id,
        layout_variant        = layout_name,
    )


# ── Tailor + PDF ──────────────────────────────────────────────────────────────

class TailorRequest(BaseModel):
    job_id: str
    # Answers from a previous missing_data round: question_id -> user answer.
    # Pass on retry so the agent can proceed without re-asking.
    supplemental_answers: Optional[dict] = None
    # Set to True to skip any cached CV and force a fresh LLM generation.
    force: bool = False
    # Language to write THIS CV in, overriding the user's stored default.
    # Lets someone reading the site in Hebrew generate one English CV for a
    # specific job without changing their standing preference.
    cv_locale: Optional[str] = None
    # Grammatical gender for a Hebrew CV ("m" / "f"): Hebrew titles are
    # gendered and a name says nothing reliable about it, so the user picks.
    # Saved to the profile and reused; None = use the saved choice, if any.
    cv_gender: Optional[str] = None


def _default_template(user_id: str) -> str:
    """
    The design every new CV opens in: the user's chosen default, else Midnight.
    It used to be Modern always, with no way to choose — so a user who
    preferred another design re-picked it on every CV.
    """
    try:
        chosen = profile_repository.get_answer(user_id, "cv_default_template")
    except Exception as exc:
        logger.warning("[resumes] default template unreadable for user=%s: %s", user_id, exc)
        chosen = None
    # A default saved before the 2026-11-29 redesign names an old design;
    # canonical_template_id maps it to its closest new one.
    return canonical_template_id(chosen) or DEFAULT_TEMPLATE


def _cv_template(user_id: str, req) -> str:
    """The design a request asked for (the one on screen), else the user's default."""
    asked = getattr(req, "template_id", None)
    return canonical_template_id(asked) or _default_template(user_id)


def _resolve_cv_gender(user_id: str, requested: Optional[str]) -> Optional[str]:
    if requested in ("m", "f"):
        try:
            profile_repository.set_answer(user_id, "cv_hebrew_gender", requested)
        except Exception as exc:
            logger.warning("[resumes] could not save cv_hebrew_gender for user=%s: %s", user_id, exc)
        return requested
    try:
        stored = profile_repository.get_answer(user_id, "cv_hebrew_gender")
    except Exception:
        stored = None
    # "n" (neutral wording) is a real answer that maps to the slash forms.
    return stored if stored in ("m", "f") else None


class TailorResponse(BaseModel):
    # "ok"           — cv_data and pdf_b64 are populated
    # "missing_data" — missing_data_requests is populated; pdf_b64 / cv_data are null
    status:                str
    cv_data:               Optional[dict] = None
    pdf_b64:               Optional[str]  = None
    missing_data_requests: list           = []
    match_score:           Optional[dict] = None   # MatchScoreResult.as_dict()
    preferred_template:    str            = DEFAULT_TEMPLATE
    # Language the returned CV is written in — the client shows it on the
    # language picker and offers the other language as a new version.
    cv_locale:             str            = "en"
    # Every language this job has a saved CV in: switching to one of these
    # loads it instead of generating it again.
    available_locales:     list[str]      = []


def _build_jd_proxy(job) -> str:
    """
    Full JD proxy for the TailorAgent prompt — includes AI analysis fields
    (fit_brief, scoring_rationale, critical_gaps) so the agent understands the
    gap context.  NOT used for match scoring.
    """
    parts = [f"{job.title} at {job.company}"]
    if job.fit_brief:
        parts.append(job.fit_brief)
    if job.scoring_rationale:
        parts.append(job.scoring_rationale)
    if job.detailed_analysis and job.detailed_analysis.critical_gaps:
        parts.append("Required: " + ", ".join(job.detailed_analysis.critical_gaps))
    return " ".join(parts)


# Negative prefixes the AI matcher emits in critical_gaps.
# Stripping them recovers the actual employer requirement.
# e.g. "No experience with Salesforce" → "salesforce"
_GAP_STRIP_PREFIXES = (
    "no experience with ", "no documented experience with ",
    "no experience in ", "no documented experience in ",
    "no background in ", "no formal background in ",
    "no direct experience", "no evidence of ",
    "lacks ", "limited experience with ", "limited experience in ",
    "no documented ", "not demonstrated: ", "gap: ", "missing: ",
    "candidate lacks ", "candidate has no ", "candidate does not ",
    "ron lacks ", "ron has no ", "ron does not ",
)


# Prepositions/articles that can lead the residual after prefix stripping
# e.g. "no direct experience" + " with X" → skip "with" to get "X"
_GAP_LEADING_SKIP = frozenset({
    "with", "in", "of", "for", "by", "on", "at", "a", "an", "the",
    # category meta-words that can lead the residual after modifier stripping
    # e.g. "lacks formal background in fintech" → skip "background" + "in" → "fintech"
    "background", "expertise", "exposure", "familiarity",
})

# First-token hard rejects — phrase is still a negative/meta statement
_GAP_FIRST_TOKEN_REJECTS = frozenset({
    "no", "not", "never", "none", "lacks", "limited", "unclear", "absent",
})

# Mid-phrase negation cut-points — stop before these so we keep only the subject
# e.g. "QBRs not mentioned in profile" → take tokens before "not" → "qbrs"
_GAP_MID_NEGATIONS = frozenset({"not", "without", "never"})


# Single-word adjective modifiers the AI inserts between "No" and the skill.
_GAP_NO_MODIFIERS = frozenset({
    "explicit", "documented", "formal", "direct", "hands-on",
    "specific", "relevant", "prior", "previous", "clear", "strong",
    "dedicated", "significant", "meaningful",
})

# Words that signal the end of the requirement (qualifier clause begins here).
_GAP_STOP_WORDS = frozenset({
    "outside", "beyond", "within", "except", "excluding", "unless",
    "other", "besides",
})

# Before-colon labels that are meta-words, not employer requirements.
# When these appear before the colon, fall through to the prefix-strip path.
_GAP_COLON_LABEL_REJECTS = frozenset({
    "missing", "gap", "note", "warning", "issue", "concern",
    "weakness", "risk", "flag",
})


def _clean_gap_phrase(gap: str) -> str:
    """
    Strip AI meta language from a critical_gaps entry and return the
    underlying employer requirement as 1-3 clean tokens.

    Handles four formats produced by the discovery agent:
      A) "Category label: no direct ..."  → extract label before colon
      B) Standard prefix: "No experience with X", "Lacks X", etc.
      C) "No [adjective] X experience..." → skip "No" + optional modifier
      D) "X not mentioned in profile"     → cut at mid-phrase negation
    """
    s = gap.lower().strip()

    # ── Format A: "Label text: negative statement" ──────────────────────────
    # e.g. "Telecom domain experience: no direct background"
    # The text before the colon IS the employer requirement label — use it.
    # Exception: if the label is itself a meta-word (e.g. "missing:"), fall through.
    colon = s.find(":")
    if colon > 3:
        before = s[:colon].rstrip(".,; ")
        b_tokens = before.split()
        if (b_tokens
                and b_tokens[0] not in _GAP_FIRST_TOKEN_REJECTS
                and b_tokens[0] not in _GAP_COLON_LABEL_REJECTS):
            # Digit-led label (e.g. "5-year threshold") is a quantifier, not a skill
            if b_tokens[0][0].isdigit():
                return ""
            while b_tokens and b_tokens[-1] in {
                "experience", "background", "skill", "skills", "expertise",
            }:
                b_tokens.pop()
            if b_tokens:
                return " ".join(b_tokens[:3])
        # If label is rejected, strip it and continue to process after-colon text
        s = s[colon + 1:].strip()

    # ── Format B: known prefix strip ────────────────────────────────────────
    stripped = False
    for prefix in _GAP_STRIP_PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix):]
            stripped = True
            break

    if not stripped:
        # ── Format C: "no [modifier] X experience" — no prefix match ────────
        tokens_c = s.split()
        if tokens_c and tokens_c[0] in _GAP_FIRST_TOKEN_REJECTS:
            skip = 1
            if len(tokens_c) > skip and tokens_c[skip] in _GAP_NO_MODIFIERS:
                skip += 1
            s = " ".join(tokens_c[skip:])
    else:
        # After a successful prefix strip, also skip a leading modifier word.
        # e.g. "no documented " + "hands-on Salesforce" → skip "hands-on"
        tokens_after = s.split()
        if tokens_after and tokens_after[0] in _GAP_NO_MODIFIERS:
            s = " ".join(tokens_after[1:])

    s = re.sub(r'\s*\(.*?\)', '', s)   # remove "(not stated)" etc.
    s = s.rstrip('.,;:()')
    tokens = s.split()

    # Skip leading prepositions that survived stripping
    while tokens and tokens[0] in _GAP_LEADING_SKIP:
        tokens.pop(0)

    # Cut at mid-phrase negation (Format D): ["qbrs", "not", ...] → ["qbrs"]
    for i, tok in enumerate(tokens):
        if i > 0 and tok in _GAP_MID_NEGATIONS:
            tokens = tokens[:i]
            break

    # Cut at qualifier clauses: "SaaS platform outside ticketing" → "SaaS platform"
    for i, tok in enumerate(tokens):
        if i > 0 and tok in _GAP_STOP_WORDS:
            tokens = tokens[:i]
            break

    # Cut at linking verbs / conjunctions after position 0.
    # "onboarding experience is X" → cut at "is" → ["onboarding"]
    # "renewal negotiations or expansion" → cut at "or" → ["renewal", "negotiations"]
    _PHRASE_CUT = frozenset({"is", "are", "was", "were", "or", "and"})
    for i, tok in enumerate(tokens):
        if i > 0 and tok in _PHRASE_CUT:
            tokens = tokens[:i]
            break

    # Drop trailing implied/noise words — multiple passes until stable
    # "management" intentionally excluded — it's meaningful in "account management",
    # "contract management", etc. and would corrupt those ATS keywords if stripped.
    _TRAILING_DROP = {"experience", "background", "skills", "skill", "workflows"}
    changed = True
    while changed and tokens:
        if tokens[-1] in _TRAILING_DROP:
            tokens.pop()
        else:
            changed = False

    if not tokens or len(tokens[0]) < 2:
        return ""
    if tokens[0] in _GAP_FIRST_TOKEN_REJECTS:
        return ""
    # Reject if first token is a digit-led quantifier (e.g. "5-year", "10+")
    if tokens[0][0].isdigit():
        return ""
    return " ".join(tokens[:3])


_GAP_CONJ_SPLIT_RE = re.compile(r'\s+(?:or|and)\s+', re.IGNORECASE)


def _extract_gap_terms(gap: str) -> list[str]:
    """
    Extract ALL employer requirement terms from one critical_gaps entry.

    Handles compound gaps joined by 'or'/'and':
      'No experience with account management or valuation'
        → ['account management', 'valuation']
      'No experience with Salesforce or HubSpot CRM'
        → ['salesforce', 'hubspot crm']

    _clean_gap_phrase handles the primary (first) term; this function
    also captures the conjunction-split tails that the single-pass
    cleaner discards.
    """
    primary = _clean_gap_phrase(gap)
    terms: list[str] = [primary] if primary else []

    # Isolate the noun portion by stripping the known AI prefix so we can
    # find the conjunction split point cleanly.
    noun_part = gap.lower().strip()
    for prefix in _GAP_STRIP_PREFIXES:
        if noun_part.startswith(prefix):
            noun_part = noun_part[len(prefix):]
            break

    # Handle Format C residual: leading reject word + optional modifier
    toks = noun_part.split()
    if toks and toks[0] in _GAP_FIRST_TOKEN_REJECTS:
        skip = 1
        if len(toks) > 1 and toks[1] in _GAP_NO_MODIFIERS:
            skip += 1
        noun_part = " ".join(toks[skip:])

    # Split at conjunctions to capture secondary requirement terms.
    # _clean_gap_phrase is safe to call on a bare noun phrase — no prefix
    # will match and no reject-word will fire, so it returns the phrase as-is
    # (modulo trailing-noise removal).
    parts = _GAP_CONJ_SPLIT_RE.split(noun_part)
    for part in parts[1:]:
        part = part.strip()
        if not part:
            continue
        term = _clean_gap_phrase(part)
        if term and term not in terms:
            terms.append(term)

    return terms


def _build_match_proxy(job) -> str:
    """
    Clean JD proxy for match scoring — ONLY employer-facing text.

    Priority 1: job.jd_text (raw scraped employer posting).
      Gives the extractor real employer language to work with.

    Priority 2: Synthetic proxy for legacy jobs (jd_text is None).
      Takes title + category + requirement terms extracted from critical_gaps
      by stripping AI meta prefixes.  Formatted as "Required: X, Y, Z"
      so the Tier 2 keyword extractor in match_score_service handles them.

    NEVER passes fit_brief or scoring_rationale as-is — they contain
    inverted-logic AI assessments ("no experience with...") that corrupt
    keyword extraction.
    """
    if job.jd_text:
        return f"{job.title} at {job.company}\n{job.jd_text}"

    # Legacy job: no raw JD stored — build a synthetic proxy.
    parts = [f"{job.title} at {job.company}"]
    if job.category:
        parts.append(job.category)

    gap_terms: list[str] = []
    seen_terms: set[str] = set()
    if job.detailed_analysis and job.detailed_analysis.critical_gaps:
        for gap in job.detailed_analysis.critical_gaps[:15]:
            for term in _extract_gap_terms(gap):
                if term not in seen_terms:
                    seen_terms.add(term)
                    gap_terms.append(term)

    if gap_terms:
        # "Required: X, Y, Z" is parsed by Tier 2 of _extract_jd_keywords
        parts.append("Required: " + ", ".join(gap_terms))

    proxy = " ".join(parts)
    logger.info(
        "[match_proxy] jd_text=None — synthetic proxy built (%d chars, %d gap terms): %s…",
        len(proxy), len(gap_terms), proxy[:120],
    )
    return proxy


@router.post(
    "/tailor", response_model=TailorResponse,
    dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit), Depends(daily_generation_limit)],
)
async def tailor_resume(req: TailorRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Run TailorAgent for a job.

    Returns one of two shapes depending on whether the agent has enough data:

    • status="ok"           — CV generated; cv_data + pdf_b64 populated.
    • status="missing_data" — Agent needs more info; missing_data_requests
                              contains questions the frontend must present to
                              the user.  Call this endpoint again with
                              supplemental_answers to complete generation.
    """
    # Whole-request wall clock. The client aborts at 180s (ApplierPreview.tsx),
    # and one request can chain JD structuring -> tailoring -> refinement ->
    # scoring, each with its own provider fallback/retries — so the total is
    # what actually matters for timeouts, not any single call's latency.
    _req_t0 = time.perf_counter()

    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == req.job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{req.job_id}' not found.")

    # ── Regenerate from scratch: purge the stale draft up front ───────────────
    # Deliberately BEFORE the LLM runs, not after. Relying on the successful
    # run's save_tailored_cv() to overwrite meant a failed regeneration left
    # the old draft intact and silently served it again on the next open —
    # the exact "loads a previously generated draft instead of fresh content"
    # symptom. Purging here makes a failure surface as "no draft" (which
    # correctly re-runs generation) rather than as stale content.
    # An explicit cv_locale on the request wins (generating one CV in another
    # language without changing the standing preference); otherwise use the
    # user's stored default. Resolved before the cache lookup because the
    # cache is language-specific — a draft written in the other language is a
    # miss, not a hit.
    cv_locale = req.cv_locale or _stored_cv_locale(user.user_id)

    if req.force:
        # Only this language's version: regenerating the Hebrew CV must not
        # throw away the English one.
        purged = clear_tailored_cv(req.job_id, user.user_id, cv_locale=cv_locale)
        logger.info(
            "[resumes/tailor] force=True for job %s — purged cached %s draft: %s",
            req.job_id, cv_locale, purged,
        )

    # ── Return cached CV if available and force=False ─────────────────────────
    if not req.force and not req.supplemental_answers:
        cached = get_tailored_cv(req.job_id, user.user_id, cv_locale=cv_locale)
        if cached and cached.get("cv_data"):
            logger.info(
                "[resumes/tailor] Cache hit for job %s — returning persisted CV", req.job_id
            )
            # Stored CVs may predate the schema unification.
            cached_cv_data = normalize_cv(cached["cv_data"], context="resumes/tailor:cache")
            try:
                cached_pdf = await build_pdf(cached_cv_data, template_id=_default_template(user.user_id), user_id=user.user_id)
            except Exception as exc:
                logger.warning("[resumes/tailor] PDF rebuild from cache failed: %s", exc)
                cached_pdf = None
            return TailorResponse(
                status             = "ok",
                cv_data            = cached_cv_data,
                pdf_b64            = base64.b64encode(cached_pdf).decode() if cached_pdf else None,
                match_score        = cached.get("match_score"),
                preferred_template = _default_template(user.user_id),
                cv_locale          = cv_locale,
                available_locales  = tailored_cv_locales(req.job_id, user.user_id),
            )

    # Persist answers before calling the agent so that even if generation fails
    # the user's answers are recorded and won't be asked again.
    # core_* answers (name, phone, location) are saved to this user's own
    # profile, where the core-field check reads them, so they are asked once.
    # All other answers go to supplemental_answers.json for JD-gap context.
    jd_answers: dict = {}
    if req.supplemental_answers:
        for qid, answer in req.supplemental_answers.items():
            if qid.startswith("core_"):
                # Strip the "core_" prefix to get the profile field name
                field = qid[len("core_"):]
                try:
                    if field == "languages":
                        save_user_languages(user.user_id, answer)
                    else:
                        save_user_personal_field(user.user_id, field, answer)
                    logger.info(
                        "[resumes/tailor] Saved core profile field '%s' for job %s",
                        field, req.job_id,
                    )
                except Exception:
                    logger.exception(
                        "[resumes/tailor] Failed to save core profile field '%s'", field
                    )
            else:
                jd_answers[qid] = answer

        if jd_answers:
            # This user's profile — not supplemental_store's process-wide file,
            # which mixed every user's answers together and was never read
            # back for anyone, so each answer was used for one CV and lost.
            try:
                from backend.services.master_profile_service import merge_answers
                n = merge_answers(jd_answers, user.user_id)
                if n:
                    logger.info(
                        "[resumes/tailor] Persisted %d supplemental answer(s) for job %s",
                        n, req.job_id,
                    )
            except Exception:
                logger.exception("[resumes/tailor] Failed to persist supplemental answers")

    auto_filled: dict[str, str] = {}

    try:
        agent  = TailorAgent(user.user_id)
        cv_gender = _resolve_cv_gender(user.user_id, req.cv_gender) if cv_locale == "he" else None
        result = await agent.tailor(
            job, supplemental_answers=jd_answers or None, cv_locale=cv_locale, cv_gender=cv_gender,
        )
    except Exception as exc:
        logger.exception("[resumes/tailor] TailorAgent failed for job %s", req.job_id)
        raise AppError("ai_failed", status_code=502, detail="CV tailoring failed. Please try again shortly.", feature="cv_tailoring") from exc

    # ── Missing data: attempt auto-fill from master profile ───────────────────
    if result["type"] == "missing_data":
        requests = result.get("requests", [])

        for item in requests:
            qid = str(item.get("id", "")).strip()
            if not qid or qid.startswith("core_"):
                continue
            cached = get_cached_answer(qid, user.user_id)
            if cached:
                auto_filled[qid] = cached

        if auto_filled:
            logger.info(
                "[resumes/tailor] Auto-filling %d answer(s) from master profile for job %s",
                len(auto_filled), req.job_id,
            )
            try:
                result = await agent.tailor(
                    job,
                    supplemental_answers={**jd_answers, **auto_filled},
                    cv_locale=cv_locale,
                    cv_gender=cv_gender,
                )
            except Exception as exc:
                logger.exception(
                    "[resumes/tailor] TailorAgent (auto-fill retry) failed for job %s", req.job_id
                )
                raise AppError("ai_failed", status_code=502, detail="CV tailoring failed. Please try again shortly.", feature="cv_tailoring") from exc

        # Still missing data after auto-fill attempt (or no hits): return only
        # the questions that were NOT resolved by the cache.
        if result["type"] == "missing_data":
            answered_ids = set(auto_filled) | set(jd_answers)
            unanswered   = [
                r for r in result.get("requests", [])
                if str(r.get("id", "")) not in answered_ids
            ]
            logger.info(
                "[resumes/tailor] TOTAL %.1fs for job %s (status=missing_data, %d question(s))",
                time.perf_counter() - _req_t0, req.job_id, len(unanswered),
            )
            return TailorResponse(
                status                = "missing_data",
                missing_data_requests = unanswered,
            )

    # ── CV ready: build PDF ───────────────────────────────────────────────────
    cv_data = normalize_cv(result["cv_data"], context="resumes")

    # Persist all JD answers (user-supplied + auto-filled) to the master profile
    # so subsequent generations for any job can benefit from the cache.
    all_answers = {**jd_answers, **auto_filled}
    if all_answers:
        try:
            merge_answers(all_answers, user.user_id)
        except Exception as exc:
            logger.warning("[resumes/tailor] merge_answers failed (non-fatal): %s", exc)

    try:
        pdf_bytes = await build_pdf(cv_data, template_id=_cv_template(user.user_id, req), user_id=user.user_id)
    except Exception as exc:
        raise _pdf_http_error(exc, context=f"resumes/tailor job={req.job_id}") from exc

    # ── Compute match score against the freshly generated cv_data ────────────
    # cv_data is always the just-produced output from TailorAgent — never cached.
    # jd_proxy is built from raw employer text (job.jd_text) when available,
    # or from a synthetic proxy derived from critical_gaps for legacy jobs.
    match_score_dict: Optional[dict] = None
    score_result = None
    jd_proxy     = _build_match_proxy(job)
    try:
        logger.info(
            "[resumes/tailor] Scoring: job_id=%s has_raw_jd=%s "
            "proxy_len=%d cv_bullets=%d",
            req.job_id,
            bool(job.jd_text),
            len(jd_proxy),
            sum(len(e.get("bullets", [])) for e in cv_data.get("experience", [])),
        )
        score_result = await compute_match_score_async(cv_data, jd_proxy, run_llm_validation=False, user_id=user.user_id)
        match_score_dict = score_result.as_dict()
        logger.info(
            "[resumes/tailor] Score: total=%d  kw=%.0f/40  skills=%.0f/35  seniority=%.0f/25  "
            "matched_kw=%d  missing_kw=%d",
            score_result.total,
            score_result.keyword_overlap,
            score_result.skills_alignment,
            score_result.seniority_alignment,
            len(score_result.matched_keywords),
            len(score_result.missing_keywords),
        )
    except Exception as exc:
        logger.warning("[resumes/tailor] Match score failed (non-fatal): %s", exc)

    # ── Auto-refinement: close gap between discovery score and CV ATS score ───
    # If the CV's ATS score falls more than 8 points below the job's fit score,
    # the TailorAgent likely dropped critical keywords due to length constraints.
    # One targeted refinement pass rewrites the weakest bullets to inject them.
    _GAP_THRESHOLD = 8.0
    if (
        score_result is not None
        and job.score > 0
        and (job.score - score_result.total) > _GAP_THRESHOLD
        and score_result.missing_keywords
    ):
        logger.info(
            "[resumes/tailor] Score gap %.1f (job=%.1f  cv=%d) exceeds threshold %.1f — "
            "triggering refinement pass. Missing: %s",
            job.score - score_result.total,
            job.score,
            score_result.total,
            _GAP_THRESHOLD,
            score_result.missing_keywords[:6],
        )
        try:
            refined_data = await agent.refine(
                cv_data          = cv_data,
                missing_keywords = score_result.missing_keywords,
                jd_context       = jd_proxy,
            )
            refined_score = await compute_match_score_async(
                refined_data, jd_proxy, run_llm_validation=False, user_id=user.user_id
            )
            logger.info(
                "[resumes/tailor] Refinement result: total=%d  (was %d  delta=%+d)",
                refined_score.total,
                score_result.total,
                refined_score.total - score_result.total,
            )
            if refined_score.total >= score_result.total:
                # Adopt refinement — rebuild PDF from the improved cv_data
                cv_data          = refined_data
                score_result     = refined_score
                match_score_dict = refined_score.as_dict()
                try:
                    pdf_bytes = await build_pdf(cv_data, template_id=_cv_template(user.user_id, req), user_id=user.user_id)
                    logger.info(
                        "[resumes/tailor] Refined PDF rebuilt for job %s", req.job_id
                    )
                except Exception as pdf_exc:
                    logger.warning(
                        "[resumes/tailor] Refined PDF build failed — keeping original PDF: %s",
                        pdf_exc,
                    )
            else:
                logger.info(
                    "[resumes/tailor] Refinement did not improve score — keeping original CV"
                )
        except Exception as exc:
            logger.warning("[resumes/tailor] Refinement pass failed (non-fatal): %s", exc)

    # ── Persist generated CV so future requests are served from cache ─────────
    try:
        save_tailored_cv(req.job_id, user.user_id, cv_data, match_score_dict, cv_locale=cv_locale)
        logger.info(
            "[resumes/tailor] Cached tailored CV for job %s (locale=%s)", req.job_id, cv_locale,
        )
    except Exception as exc:
        logger.warning("[resumes/tailor] Failed to cache CV (non-fatal): %s", exc)

    _elapsed = time.perf_counter() - _req_t0
    logger.info(
        "[resumes/tailor] TOTAL %.1fs for job %s (status=ok) — client aborts at 180s",
        _elapsed, req.job_id,
    )
    if _elapsed > 120:
        logger.warning(
            "[resumes/tailor] SLOW generation: %.1fs for job %s — approaching the "
            "180s client abort. Check preceding llm_client lines for provider "
            "fallbacks/retries.",
            _elapsed, req.job_id,
        )

    # Counts against the daily cap (backend/api/deps.py's
    # daily_generation_limit) ONLY here — this is the one path in this route
    # that actually ran the agent. The cache-hit return above and the
    # missing_data return earlier never reach this line, so neither burns a
    # generation the user didn't get. Best-effort: a logging failure here
    # must not turn a successful generation into a 500 for the user.
    try:
        from backend.repositories import cv_generation_repository
        cv_generation_repository.record(user.user_id, req.job_id)
    except Exception as exc:
        logger.warning("[resumes/tailor] Failed to log generation for daily cap: %s", exc)

    return TailorResponse(
        status             = "ok",
        cv_data            = cv_data,
        pdf_b64            = base64.b64encode(pdf_bytes).decode(),
        match_score        = match_score_dict,
        preferred_template = _default_template(user.user_id),
        cv_locale          = cv_locale,
        available_locales  = tailored_cv_locales(req.job_id, user.user_id),
    )


# ── Cached CV retrieval ───────────────────────────────────────────────────────

from fastapi.responses import Response as _FastAPIResponse


# ── Asynchronous generation ───────────────────────────────────────────────────
#
# Tailoring takes 60-90s (measured: one production run spent 79.5s in the LLM
# alone, after a Gemini 503 forced an Anthropic fallback). Holding an HTTP
# connection open that long does not survive the path between browser and
# backend: on Vercel the /api/* rewrite is handled by the platform gateway,
# which applies its own timeout. `experimental.proxyTimeout` in
# next.config.mjs raises the limit only for Next's own Node proxy, so the
# setting is honoured in local dev and ignored in production — which is
# exactly why this worked on every machine and failed the first time a real
# user pressed the button. The backend had already produced a valid CV; the
# response had nowhere to go, and the UI showed "Unknown error".
#
# So the long work is detached from the request. Start returns immediately
# with a task id; the client polls. No single request is ever long enough for
# an intermediary to have an opinion about it.
#
# Task state is in-memory, which is a deliberate limit rather than an
# oversight: it is lost on restart and not shared across instances (the
# service runs one). That is survivable because the finished CV is persisted
# by the existing save_tailored_cv() path, so a client that loses its task can
# still recover the result from /cached/{job_id}. Durable task state belongs
# in Postgres if this ever needs to outlive a deploy or scale past one
# instance.

_TASK_TTL_S = 1800          # keep finished tasks half an hour for late pollers
_TASKS: dict[str, dict] = {}


def _reap_tasks() -> None:
    """Drop tasks past their TTL so the map cannot grow without bound."""
    now = time.time()
    for tid in [t for t, v in _TASKS.items() if now - v["updated_at"] > _TASK_TTL_S]:
        _TASKS.pop(tid, None)


@router.post(
    "/tailor/start",
    dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit), Depends(daily_generation_limit)],
)
async def start_tailor_resume(
    req: TailorRequest, user: CurrentUser = Depends(get_current_user)
):
    """
    Begin a tailoring run and return a task id immediately.

    The rate limit and daily quota are enforced here, on the request the user
    actually made, rather than inside the background task — a quota rejection
    has to reach the caller as a 429 they can act on, not as a task that
    quietly reports failure later.
    """
    _reap_tasks()
    task_id = str(_uuid.uuid4())
    _TASKS[task_id] = {
        "status":     "pending",
        "user_id":    user.user_id,
        "job_id":     req.job_id,
        "result":     None,
        "detail":     None,
        "created_at": time.time(),
        "updated_at": time.time(),
    }

    async def _run() -> None:
        try:
            result = await tailor_resume(req, user)
            _TASKS[task_id].update(status="done", result=result)
        except HTTPException as exc:
            # Preserve the status code the synchronous path would have
            # returned; the client branches on it (402 quota, 404 missing job).
            _TASKS[task_id].update(
                status="error", detail=str(exc.detail), status_code=exc.status_code
            )
        except Exception as exc:
            logger.exception("[resumes/tailor/start] task %s failed", task_id)
            _TASKS[task_id].update(status="error", detail=str(exc), status_code=500)
        finally:
            _TASKS[task_id]["updated_at"] = time.time()
            _TASKS[task_id].pop("_task", None)

    # Hold a strong reference. asyncio keeps only a weak one, so a task with
    # no live reference can be garbage-collected mid-flight — the generation
    # would stop partway through and the task would sit at "pending" forever,
    # which is indistinguishable from slow. Dropped in the finally above.
    _TASKS[task_id]["_task"] = _asyncio.create_task(_run())
    logger.info(
        "[resumes/tailor/start] task=%s job=%s user=%s", task_id, req.job_id, user.user_id
    )
    return {"task_id": task_id, "status": "pending"}


@router.get("/tailor/status/{task_id}")
async def get_tailor_status(task_id: str, user: CurrentUser = Depends(get_current_user)):
    """
    Report a task's progress, and hand back the CV once it is finished.

    A task is readable only by the user who started it. Without that check a
    task id — which is guessable in bulk far more easily than a CV is — would
    expose another person's generated resume.
    """
    task = _TASKS.get(task_id)
    if task is None:
        # Expired, lost to a restart, or never existed. The client's correct
        # move is the same in all three cases: fall back to /cached/{job_id}.
        raise AppError("task_expired", status_code=404, detail="Unknown or expired task.")
    if task["user_id"] != user.user_id:
        raise AppError("task_expired", status_code=404, detail="Unknown or expired task.")

    if task["status"] == "done":
        return {"status": "done", "result": task["result"]}
    if task["status"] == "error":
        return {
            "status":      "error",
            "detail":      task["detail"],
            "status_code": task.get("status_code", 500),
        }
    return {"status": "pending", "elapsed_s": round(time.time() - task["created_at"], 1)}


@router.get("/cached/{job_id}")
async def get_cached_resume(
    job_id: str,
    cv_locale: Optional[str] = None,
    user: CurrentUser = Depends(get_current_user),
):
    """
    Return the cached tailored CV for a job without calling the LLM — the
    version in cv_locale when given, else the most recent one.
    Returns 204 No Content if there is none.
    """
    cached = get_tailored_cv(job_id, user.user_id, cv_locale=cv_locale)
    if not cached or not cached.get("cv_data"):
        return _FastAPIResponse(status_code=204)

    cv_data = normalize_cv(cached["cv_data"], context="resumes/cached")
    try:
        pdf_bytes = await build_pdf(cv_data, template_id=_default_template(user.user_id), user_id=user.user_id)
        pdf_b64   = base64.b64encode(pdf_bytes).decode()
    except Exception as exc:
        logger.warning("[resumes/cached] PDF rebuild failed for job %s: %s", job_id, exc)
        pdf_b64 = None

    return TailorResponse(
        status             = "ok",
        cv_data            = cv_data,
        pdf_b64            = pdf_b64,
        match_score        = cached.get("match_score"),
        preferred_template = _default_template(user.user_id),
        cv_locale          = cached.get("cv_locale") or "en",
        available_locales  = tailored_cv_locales(job_id, user.user_id),
    )


# ── Copilot targeted edit ─────────────────────────────────────────────────────

class CopilotRequest(BaseModel):
    job_id:       str
    cv_data:      dict
    user_prompt:  str = Field(..., max_length=10_000)
    chat_history: Optional[list[dict]] = None
    # The design on screen: the edited PDF comes back in it, not in Modern.
    template_id:  Optional[str] = None


class CopilotResponse(BaseModel):
    status:          str
    message:         Optional[str]  = None   # explanation for warning / rejected
    changes_summary: Optional[str]  = None   # what was added/removed/edited (success only)
    cv_data:         Optional[dict] = None
    pdf_b64:         Optional[str]  = None
    match_score:     Optional[dict] = None
    # RFC 6902 operations describing this edit. The server has ALREADY applied
    # them — cv_data above is authoritative — but the client gets the ops too so
    # the Live Editor can update the touched fields in place instead of
    # re-rendering the document. Empty when nothing changed or the edit was
    # refused. See backend/services/cv_patch_service.py.
    patch:           list[dict]     = []


@router.post("/copilot", response_model=CopilotResponse, dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def copilot_edit(req: CopilotRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Apply a targeted, plain-English editing instruction to an existing cv_data.

    The CopilotAgent mutates only the fields the instruction targets,
    then recomputes match score, saves to cache, and returns the rebuilt PDF.
    """
    print(f"=== DEBUG [resumes/copilot] job_id={req.job_id}  prompt_len={len(req.user_prompt)}  cv_keys={list(req.cv_data.keys()) if req.cv_data else None} ===")

    if not req.user_prompt.strip():
        raise AppError("empty_message", status_code=422, detail="user_prompt must not be empty.")
    if not req.cv_data:
        raise HTTPException(status_code=422, detail="cv_data must not be empty.")

    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == req.job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{req.job_id}' not found.")

    try:
        agent  = CopilotAgent()
        result = await agent.edit(
            cv_data        = req.cv_data,
            user_prompt    = req.user_prompt,
            master_profile = get_profile(user.user_id),
            chat_history   = req.chat_history,
            user_id        = user.user_id,
        )
    except Exception as exc:
        logger.exception("[resumes/copilot] CopilotAgent failed for job %s", req.job_id)
        raise AppError("ai_failed", status_code=502, detail="Copilot edit failed. Please try again shortly.", feature="cv_edit") from exc

    # ── warning / rejected: skip rebuild, return agent's message immediately ──
    if result["status"] in ("warning", "rejected"):
        logger.info(
            "[resumes/copilot] %s for job %s: %s",
            result["status"], req.job_id, (result.get("message") or "")[:100],
        )
        return CopilotResponse(
            status          = result["status"],
            message         = result.get("message"),
            changes_summary = None,
        )

    # ── success: rebuild PDF, recompute score, save to cache ─────────────────
    cv_data = normalize_cv(result["cv_data"], context="resumes")

    # Re-inject canonical static sections (education, military, skills) from
    # THIS USER's profile after every Copilot edit.  This guarantees these
    # sections are never silently dropped when the LLM merely forgets to
    # include them, and ensures the canonical profile dates/unit/role are
    # always present in that case. respect_deletions=True means an explicit
    # null/[] the CopilotAgent wrote for one of these keys (an intentional
    # user deletion) is honored instead of being overwritten from the Master
    # Profile.
    cv_data = _inject_static_sections(
        cv_data, respect_deletions=True, user_id=user.user_id, jd_text=job.jd_text or ""
    )

    try:
        pdf_bytes = await build_pdf(cv_data, template_id=_cv_template(user.user_id, req), user_id=user.user_id)
    except Exception as exc:
        raise _pdf_http_error(exc, context=f"resumes/copilot job={req.job_id}") from exc

    match_score_dict: Optional[dict] = None
    score_result = None
    jd_proxy = _build_match_proxy(job)
    try:
        score_result     = await compute_match_score_async(cv_data, jd_proxy, run_llm_validation=False, user_id=user.user_id)
        match_score_dict = score_result.as_dict()
        logger.info(
            "[resumes/copilot] Score after edit: total=%d  kw=%.0f/40  skills=%.0f/35  "
            "exp_count=%d  prompt=%r",
            score_result.total,
            score_result.keyword_overlap,
            score_result.skills_alignment,
            len(cv_data.get("experience", [])),
            req.user_prompt[:60],
        )
    except Exception as exc:
        logger.warning(
            "[resumes/copilot] Match score computation FAILED (score will be null in response): %s",
            exc, exc_info=True,
        )

    # ── Auto-refinement: same logic as /tailor — close the keyword gap ────────
    # When the user restores a large block (e.g. GO-OUT) via Copilot, the
    # reinserted bullets may not be JD-optimised. If the score is still well
    # below the job's fit score, run one TailorAgent.refine() pass to rewrite
    # the weakest bullets and embed missing keywords — then adopt the result
    # only if it improves the score.
    #
    # Destructive-edit guard: if the user intentionally deleted experience
    # entries or significantly shrunk the experience section, refinement must
    # not run — it would hallucinate missing JD keywords into the remaining
    # unrelated bullets to artificially restore the score.
    _orig_exp_count = len(req.cv_data.get("experience", []))
    _new_exp_count  = len(cv_data.get("experience", []))
    _orig_exp_chars = len(_cv_experience_text(req.cv_data))
    _new_exp_chars  = len(_cv_experience_text(cv_data))
    _is_destructive = (
        _new_exp_count < _orig_exp_count
        or (
            _orig_exp_chars > 0
            and (_orig_exp_chars - _new_exp_chars) / _orig_exp_chars > 0.15
        )
    )
    if _is_destructive:
        logger.info(
            "[resumes/copilot] Destructive edit detected (exp entries %d→%d, "
            "exp chars %d→%d) — skipping refinement loop",
            _orig_exp_count, _new_exp_count,
            _orig_exp_chars, _new_exp_chars,
        )

    _GAP_THRESHOLD = 8.0
    if (
        not _is_destructive
        and
        score_result is not None
        and job.score > 0
        and (job.score - score_result.total) > _GAP_THRESHOLD
        and score_result.missing_keywords
    ):
        logger.info(
            "[resumes/copilot] Score gap %.1f (job=%.1f  cv=%d) exceeds threshold %.1f — "
            "triggering refinement pass. Missing: %s",
            job.score - score_result.total,
            job.score,
            score_result.total,
            _GAP_THRESHOLD,
            score_result.missing_keywords[:6],
        )
        try:
            tailor_agent  = TailorAgent(user.user_id)
            refined_data  = await tailor_agent.refine(
                cv_data          = cv_data,
                missing_keywords = score_result.missing_keywords,
                jd_context       = jd_proxy,
            )
            refined_score = await compute_match_score_async(
                refined_data, jd_proxy, run_llm_validation=False, user_id=user.user_id
            )
            logger.info(
                "[resumes/copilot] Refinement result: total=%d  (was %d  delta=%+d)",
                refined_score.total,
                score_result.total,
                refined_score.total - score_result.total,
            )
            if refined_score.total >= score_result.total:
                cv_data          = refined_data
                score_result     = refined_score
                match_score_dict = refined_score.as_dict()
                try:
                    pdf_bytes = await build_pdf(cv_data, template_id=_cv_template(user.user_id, req), user_id=user.user_id)
                    logger.info(
                        "[resumes/copilot] Refined PDF rebuilt for job %s", req.job_id
                    )
                except Exception as pdf_exc:
                    logger.warning(
                        "[resumes/copilot] Refined PDF build failed — keeping pre-refinement PDF: %s",
                        pdf_exc,
                    )
            else:
                logger.info(
                    "[resumes/copilot] Refinement did not improve score — keeping Copilot output"
                )
        except Exception as exc:
            logger.warning("[resumes/copilot] Refinement pass failed (non-fatal): %s", exc)

    # ── Orphaned skills pruning ───────────────────────────────────────────────
    # After the Copilot edit and any refinement, skills that no longer appear
    # in any experience bullet or role title earn zero ATS credit (zone-based
    # scoring ignores them) and reduce CV credibility.  Strip them now so
    # the rendered PDF and cached cv_data stay internally consistent.
    try:
        exp_text   = _cv_experience_text(cv_data)
        categories = (cv_data.get("skills") or {}).get("categories", [])
        pruned_cats: list[dict] = []
        removed_count = 0
        for cat in categories:
            original_items = cat.get("items") or []
            kept_items     = [
                item for item in original_items
                if _is_experience_backed(item.lower(), exp_text)
            ]
            removed_count += len(original_items) - len(kept_items)
            if kept_items:
                pruned_cats.append({**cat, "items": kept_items})

        if removed_count:
            logger.info(
                "[resumes/copilot] Pruned %d orphaned skill(s) not backed by experience",
                removed_count,
            )
            cv_data = {**cv_data, "skills": {"categories": pruned_cats}}
            # Rebuild PDF so the visual skills sidebar reflects the pruned list
            try:
                pdf_bytes = await build_pdf(cv_data, template_id=_cv_template(user.user_id, req), user_id=user.user_id)
            except Exception as pdf_exc:
                logger.warning(
                    "[resumes/copilot] PDF rebuild after skills pruning failed: %s", pdf_exc
                )
            # Recompute score — pruned skills were already zero-credit, so the
            # delta should be negligible, but we want the cache to be exact.
            try:
                score_result     = await compute_match_score_async(
                    cv_data, jd_proxy, run_llm_validation=False, user_id=user.user_id
                )
                match_score_dict = score_result.as_dict()
            except Exception as score_exc:
                logger.warning(
                    "[resumes/copilot] Score recomputation after pruning failed: %s", score_exc
                )
    except Exception as exc:
        logger.warning("[resumes/copilot] Skills pruning step failed (non-fatal): %s", exc)

    # ── Draft mode ─────────────────────────────────────────────────────────────
    # Copilot edits are session-scoped by design: they must NOT be written to
    # the persistent cache here. The frontend holds this response's cv_data as
    # a local draft; it only becomes durable if the user explicitly calls
    # POST /save-cv ("Save Changes to Base Profile"). If the modal is closed
    # without saving, the next /cached/{job_id} read returns the last
    # explicitly-persisted state (from /tailor or a prior /save-cv), not this
    # edit — this is what makes Copilot edits temporary/undoable across
    # sessions instead of silently permanent.
    # Recompute the patch here rather than forwarding the agent's ops. Between
    # the agent returning and this point the route re-injects canonical static
    # sections, clamps limits and may run a refine() pass — so the agent's ops
    # describe an intermediate document, not the one being returned. Diffing the
    # request's cv_data against the final cv_data is the only version the client
    # can apply optimistically and still land exactly where the server did.
    from backend.services.cv_patch_service import diff_cv
    final_patch = diff_cv(req.cv_data, cv_data)
    logger.info("[resumes/copilot] job=%s returning %d patch op(s)", req.job_id, len(final_patch))

    return CopilotResponse(
        status          = "success",
        changes_summary = result.get("changes_summary"),
        cv_data         = cv_data,
        pdf_b64         = base64.b64encode(pdf_bytes).decode(),
        match_score     = match_score_dict,
        patch           = final_patch,
    )


# ── Explicit draft save ───────────────────────────────────────────────────────

class SaveCvRequest(BaseModel):
    job_id:      str
    cv_data:     dict
    match_score: Optional[dict] = None
    # Language the edited CV is written in. Sent by the editor so a Hebrew
    # CV is not re-cached as English, which would make the next open treat
    # it as a language mismatch and silently regenerate over the user's
    # manual edits.
    cv_locale:   Optional[str] = None


@router.post("/save-cv")
async def save_cv(req: SaveCvRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Explicitly persist the caller-supplied cv_data (+ match_score) as the
    saved base state for this job — the "Save Changes to Base Profile" action.

    This is the ONLY way Copilot/LiveEditor edits become durable. /tailor
    still auto-persists its own freshly-generated output (that's the base
    profile CV, not a draft edit); /copilot no longer does.
    """
    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == req.job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{req.job_id}' not found.")

    # An older client may not say. The CV's own text is a better witness
    # than the user's default language: the default filed a Hebrew edit
    # under English and overwrote the English version (one CV is kept per
    # language since #134).
    from backend.services.pdf_builder import detect_cv_locale
    saved_locale = req.cv_locale or detect_cv_locale(req.cv_data)
    save_tailored_cv(req.job_id, user.user_id, req.cv_data, req.match_score, cv_locale=saved_locale)
    logger.info(
        "[resumes/save-cv] Explicitly saved draft CV for job %s (locale=%s)",
        req.job_id, saved_locale,
    )
    return {"status": "ok"}


# ── Gatekeeper revision ───────────────────────────────────────────────────────

class ReviseRequest(BaseModel):
    job_id:        str
    revision_text: str = Field(..., max_length=10_000)
    cv_data:       dict


class ReviseResponse(BaseModel):
    status:  str                # "approved" | "rejected"
    message: str                # rejection reason or empty string
    cv_data: Optional[dict]     # updated cv_data (if approved)
    pdf_b64: Optional[str]      # base64 PDF (if approved)


@router.post("/revise", response_model=ReviseResponse, dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def revise_resume(req: ReviseRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Submit a revision request for a tailored CV.

    The RevisionGatekeeper evaluates the request against hard constraints
    (single-page limit, no fabrication, relevance preservation) and either:
      • Applies the revision and returns updated cv_data + PDF (status="approved")
      • Rejects the request with a plain-English explanation  (status="rejected")
    """
    if not req.revision_text.strip():
        raise AppError("empty_message", status_code=422, detail="revision_text must not be empty.")
    if not req.cv_data:
        raise HTTPException(status_code=422, detail="cv_data must not be empty.")

    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == req.job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{req.job_id}' not found.")

    try:
        gk     = RevisionGatekeeper(user.user_id)
        result = await gk.revise(
            revision_text = req.revision_text,
            cv_data       = req.cv_data,
            job           = job,
        )
    except Exception as exc:
        logger.exception("[resumes/revise] Gatekeeper failed for job %s", req.job_id)
        raise AppError("ai_failed", status_code=502, detail="Revision failed. Please try again shortly.", feature="cv_revision") from exc

    pdf_b64: Optional[str] = None
    if result.pdf_bytes:
        pdf_b64 = base64.b64encode(result.pdf_bytes).decode()

    return ReviseResponse(
        status  = result.status,
        message = result.message,
        cv_data = result.cv_data,
        pdf_b64 = pdf_b64,
    )


# ── Templates list ────────────────────────────────────────────────────────────

@router.get("/templates")
async def list_templates(user: CurrentUser = Depends(get_current_user)):
    """The available CV designs and the one this user opens new CVs in."""
    return {"templates": TEMPLATE_REGISTRY, "default_template": _default_template(user.user_id)}


class DefaultTemplateRequest(BaseModel):
    template_id: str


@router.post("/default-template")
async def set_default_template(req: DefaultTemplateRequest, user: CurrentUser = Depends(get_current_user)):
    """Make this design the one every new CV opens in."""
    if req.template_id not in TEMPLATE_IDS:
        raise AppError("invalid_input", status_code=422, detail=f"Unknown template '{req.template_id}'.")
    profile_repository.set_answer(user.user_id, "cv_default_template", req.template_id)
    return {"default_template": req.template_id}


# ── Render PDF (Live Editor + template switching) ─────────────────────────────

class RenderPdfRequest(BaseModel):
    cv_data:     dict
    template_id: str = DEFAULT_TEMPLATE


@router.get("/render-queue")
async def render_queue(user: CurrentUser = Depends(get_current_user)):
    """
    How busy PDF rendering is right now: renders ahead and an estimated wait.
    Polled by the frontend while a render is pending, to show a countdown.
    """
    from backend.services.chromium_slot import queue_status
    return queue_status()


@router.post("/render-pdf", dependencies=[Depends(pdf_rate_limit)])
async def render_pdf(req: RenderPdfRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Render cv_data with the chosen template and return a base64 PDF.
    No LLM call — pure rendering only. Used by the Live Editor for
    template switching and final export.
    """
    try:
        pdf_bytes = await build_pdf(req.cv_data, template_id=req.template_id, user_id=user.user_id)
    except Exception as exc:
        raise _pdf_http_error(exc, context=f"resumes/render-pdf template={req.template_id}") from exc

    return {"pdf_b64": base64.b64encode(pdf_bytes).decode()}


def _cv_filename(user_id: str, ext: str = "pdf") -> tuple[str, str]:
    """
    Build the download filename, returning (ascii_fallback, utf8_original).

    Content-Disposition is a latin-1 header. An Israeli candidate whose profile
    name is in Hebrew would make a naive f-string raise UnicodeEncodeError at
    response time — the download fails for exactly the users this product is
    built for. RFC 6266/5987 solves it: a plain ASCII `filename=` that every
    client understands, plus a `filename*=UTF-8''…` that modern browsers prefer
    and which preserves the real name.
    """
    from urllib.parse import quote

    try:
        personal = get_profile(user_id).get("personal", {}) or {}
        name = str(personal.get("name") or "").strip()
    except Exception:
        name = ""

    safe = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    ascii_name = f"{safe}_CV.{ext}" if safe else f"CV.{ext}"

    utf8_source = f"{name} CV.{ext}" if name else f"CV.{ext}"
    return ascii_name, quote(utf8_source, safe="")


@router.post("/export-pdf", dependencies=[Depends(pdf_rate_limit)])
async def export_pdf(req: RenderPdfRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Stream the CV as a raw PDF binary for a one-click browser download.

    Distinct from /render-pdf, which returns base64 and exists because the
    preview embeds the document as a data: URI. Base64 is the wrong transport
    for a download — it inflates the payload ~33%, forces the whole file
    through a JSON string, and leaves the client to reconstruct bytes it never
    needed to decode. This returns the bytes.

    Content-Disposition: attachment is what makes it a download rather than a
    navigation, so no print dialog or viewer tab is involved at any point.
    """
    try:
        pdf_bytes = await build_pdf(req.cv_data, template_id=req.template_id, user_id=user.user_id)
    except Exception as exc:
        raise _pdf_http_error(exc, context=f"resumes/export-pdf template={req.template_id}") from exc

    ascii_name, utf8_name = _cv_filename(user.user_id)
    logger.info("[resumes/export-pdf] streaming %d bytes as %r (template=%s)",
                len(pdf_bytes), ascii_name, req.template_id)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
            "Content-Length": str(len(pdf_bytes)),
            # The document is per-user and regenerated on every edit; a cached
            # copy would hand someone last week's CV after they changed it.
            "Cache-Control": "no-store",
        },
    )


@router.post("/export-docx")
async def export_docx(req: RenderPdfRequest, user: CurrentUser = Depends(get_current_user)):
    """
    The same CV as a Word file, for application forms that read Hebrew badly
    from our PDFs (docs/research/12-cv-rulebook-review.md). One plain column
    whatever design the PDF uses; template_id is accepted and ignored.
    Built in Python, no Chromium, so it needs no PDF slot.
    """
    from backend.services.docx_builder import build_docx

    docx_bytes = build_docx(req.cv_data, user_id=user.user_id)
    ascii_name, utf8_name = _cv_filename(user.user_id, "docx")
    logger.info("[resumes/export-docx] streaming %d bytes as %r", len(docx_bytes), ascii_name)
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
            "Content-Length": str(len(docx_bytes)),
            "Cache-Control": "no-store",
        },
    )


# ── Match Score ───────────────────────────────────────────────────────────────

class MatchScoreRequest(BaseModel):
    job_id:         str
    cv_data:        dict
    llm_validation: bool = False   # False = Phase 1 only (<100ms) for Live Editor


class MatchScoreResponse(BaseModel):
    total:               float
    keyword_overlap:     float
    skills_alignment:    float
    seniority_alignment: float
    matched_keywords:    list[str] = []
    missing_keywords:    list[str] = []
    matched_skills:      list[str] = []
    missing_skills:      list[str] = []
    suggestions:         list[str] = []
    llm_validated:       bool      = False
    
    # JOB-20: Dynamic culture fit scoring dimensions
    culture_delta:       Optional[float] = None
    culture_alignment:   Optional[float] = None
    culture_category:    Optional[str]   = None
    culture_note:        Optional[str]   = None

    # Bullet-level skills-gap mapping (CVParser/LiveEditor integration) —
    # see match_score_service.py's _map_bullet_matches(). Each entry:
    # {experience_index, bullet_index, matched_terms, seniority_aligned}.
    bullet_matches:      list[dict] = []


@router.post("/match-score", response_model=MatchScoreResponse, dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def match_score(req: MatchScoreRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Compute a 0-100 ATS match score between cv_data and the stored job.
    Set llm_validation=False for instant re-score from the Live Editor.
    """
    all_jobs = job_store.get_all(user.user_id)
    job      = next((j for j in all_jobs if j.job_id == req.job_id), None)
    if job is None:
        raise AppError("job_not_found", status_code=404, detail=f"Job '{req.job_id}' not found.")

    jd_proxy = _build_match_proxy(job)

    try:
        result = await compute_match_score_async(
            req.cv_data, jd_proxy, run_llm_validation=req.llm_validation, user_id=user.user_id,
            job_location=job.location or "",
        )
    except Exception as exc:
        logger.exception("[resumes/match-score] Scoring failed for job %s", req.job_id)
        raise AppError("ai_failed", status_code=502, detail="Match scoring failed. Please try again shortly.", feature="match_scoring") from exc

    return MatchScoreResponse(
        total               = result.total,
        keyword_overlap     = result.keyword_overlap,
        skills_alignment    = result.skills_alignment,
        seniority_alignment = result.seniority_alignment,
        matched_keywords    = result.matched_keywords,
        missing_keywords    = result.missing_keywords,
        matched_skills      = result.matched_skills,
        missing_skills      = result.missing_skills,
        suggestions         = result.suggestions,
        llm_validated       = result.llm_validated,
        culture_delta       = result.culture_delta,
        culture_alignment   = result.culture_alignment,
        culture_category    = result.culture_category,
        culture_note        = result.culture_note,
        bullet_matches      = result.bullet_matches,
    )
