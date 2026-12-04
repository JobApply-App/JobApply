"""
Profile API routes — Master Profile + Researcher Agent + Conversational Onboarding.

Endpoints
---------
GET  /api/profile                      — full master profile
PUT  /api/profile/personal             — update a personal field (phone, location)
PUT  /api/profile/metrics              — upsert supplemental Q&A answers
GET  /api/profile/research             — get cached enriched entities
POST /api/profile/research             — trigger researcher agent and return results

── Conversational Onboarding (Profile Builder) ──────────────────────────────────
POST /api/profile/interview/start      — create a new interview session
POST /api/profile/interview/message    — send a user message, get agent reply + state
GET  /api/profile/interview/{id}       — fetch current session state
POST /api/profile/interview/{id}/upload — upload a document for claim verification
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.core.errors import AppError
from backend.api.deps import CurrentUser, get_current_user, daily_ai_spend_limit, llm_rate_limit, standard_rate_limit
from backend.core.database import ENGINE
from backend.models.profile import ProfileEntityRow
from backend.repositories import evidence_repository
from backend.repositories import profile_repository
from backend.repositories import profile_entity_repository
from backend.services.master_profile_service import (
    get_enriched_entities,
    get_enriched_entity,
    load,
    merge_answers,
    merge_parsed_contact,
    save,
    save_enriched_entities,
)
from backend.services.profile_update_service import ProfileUpdateService
from backend.services.israel_cities import CITY_BY_NAME, RADIUS_OPTIONS_KM
from backend.services.industry_groups import GROUPS, clean as clean_industries
from backend.services.confidence_math import compute_decoupled_score, EvidenceRow, verification_status
from backend.services.confidence_matrix_service import (
    compute_breakdown,
    compute_radar,
    resolve_category,
    load_entities_and_evidence,
)

logger = logging.getLogger(__name__)
# Phase 4 invariant: every route carries at least the standard per-user budget.
# LLM-backed routes (cv-upload, research, interview message/resume/upload)
# additionally attach llm_rate_limit per-route.
router = APIRouter(dependencies=[Depends(standard_rate_limit)])


def _parse_ev_dt(value) -> datetime:
    """
    Parse an evidence_records.verified_at value to a timezone-aware datetime.

    SQLite stores verified_at as a plain ISO string (e.g. "2024-06-01T12:00:00"
    or "2024-06-01T12:00:00+00:00" or "2024-06-01T12:00:00Z").
    Python 3.9's fromisoformat() does NOT handle the Z suffix, so we strip and
    replace it manually before parsing.  Unknown formats fall back to utcnow().
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


# ── POST /api/profile/init ─────────────────────────────────────────────────────

@router.post("/init")
async def init_profile(user: CurrentUser = Depends(get_current_user)):
    """
    Idempotent: creates the master_profiles row for the authenticated user if
    it does not already exist.  Called immediately after sign-up so every user
    has a DB record from the moment they register.
    """
    db = Session(ENGINE)
    try:
        now = datetime.now(timezone.utc).isoformat()
        row, created = profile_repository.get_or_create(db, user.user_id, now=now)
        if not created:
            return {"status": "ok", "created": False}

        profile_repository.save(db, row)
        db.commit()
        logger.info("[profile/init] Created master_profiles row for %s", user.user_id)
        return {"status": "ok", "created": True}

    except Exception as exc:
        db.rollback()
        logger.exception("[profile/init] Failed to init profile for %s", user.user_id)
        raise HTTPException(
            status_code=500,
            detail="Failed to initialize profile. Please try again shortly.",
        ) from exc
    finally:
        db.close()


# ── GET /api/profile ──────────────────────────────────────────────────────────

@router.get("")
async def get_profile(user: CurrentUser = Depends(get_current_user)):
    """Return the full master profile for the authenticated user."""
    from backend.services.user_profile_store import load as user_load
    return user_load(user.user_id)


# ── GET /api/profile/view ─────────────────────────────────────────────────────

@router.get("/view")
async def get_profile_view(user: CurrentUser = Depends(get_current_user)):
    """The profile as the Profile page shows it: contact details, summary, the
    whole experience timeline (most recent first), education and languages,
    merged from Ariel's sections and the uploaded CV (services/user_profile.py)."""
    from backend.services.user_profile import get_profile as composed_profile
    return composed_profile(user.user_id)


# ── PUT /api/profile/personal ─────────────────────────────────────────────────

class PersonalFieldRequest(BaseModel):
    field: str   # "phone" | "location" | "email" | "linkedin_url"
    value: str


@router.put("/personal")
async def update_personal(
    req:  PersonalFieldRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """Update a single personal field in the authenticated user's master profile."""
    from backend.services.user_profile_store import load as user_load, save as user_save
    allowed = {"phone", "location", "email", "linkedin_url", "full_name"}
    if req.field not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Field '{req.field}' is not editable via this endpoint. "
                   f"Allowed: {sorted(allowed)}.",
        )
    profile = user_load(user.user_id)
    profile.setdefault("personal", {})[req.field] = req.value.strip()
    user_save(user.user_id, profile)
    return {"status": "ok", "field": req.field}


# ── POST /api/profile/hebrew-name ─────────────────────────────────────────────

class HebrewNameRequest(BaseModel):
    name_he: str = Field(min_length=1, max_length=60)


@router.post("/hebrew-name")
async def update_hebrew_name(req: HebrewNameRequest, user: CurrentUser = Depends(get_current_user)):
    """The name as written in Hebrew, shown on Hebrew CVs (founder, 2026-12-04).
    Saved where the pre-CV question saves it and get_profile() reads it first."""
    from backend.services.user_profile import save_user_personal_field
    if not save_user_personal_field(user.user_id, "name_he", req.name_he):
        raise HTTPException(status_code=422, detail="Name is empty.")
    return {"status": "ok", "name_he": req.name_he.strip()}


# ── POST /api/profile/languages ───────────────────────────────────────────────

class LanguageItem(BaseModel):
    language: str = Field(max_length=40)
    level:    str = Field(max_length=40)


class LanguagesRequest(BaseModel):
    languages: List[LanguageItem] = Field(min_length=1, max_length=5)


@router.post("/languages")
async def update_languages(
    req:  LanguagesRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """Replace the languages on the user's profile, each with one of the five
    levels the CV uses. Every CV prints this list (founder, 2026-12-03)."""
    import json
    from backend.services.user_profile import LANGUAGE_LEVELS, parse_languages_answer, save_user_languages
    raw = json.dumps([l.model_dump() for l in req.languages])
    langs = parse_languages_answer(raw)
    if not langs or any(not l["level"] for l in langs):
        raise HTTPException(status_code=422, detail=f"every language needs a level, one of {list(LANGUAGE_LEVELS)}")
    save_user_languages(user.user_id, raw)
    return {"status": "ok", "languages": langs}


# ── PUT /api/profile/metrics ──────────────────────────────────────────────────

class MetricsRequest(BaseModel):
    answers: dict[str, str]   # question_id -> answer


@router.put("/metrics")
async def update_metrics(
    req:  MetricsRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """Upsert supplemental Q&A answers into the authenticated user's profile."""
    from backend.services.user_profile_store import merge_answers as user_merge
    if not req.answers:
        raise HTTPException(status_code=422, detail="answers must not be empty.")
    n = user_merge(user.user_id, req.answers)
    return {"status": "ok", "new_entries": n}


# ── GET /api/profile/research ─────────────────────────────────────────────────

@router.get("/research")
async def get_research(user: CurrentUser = Depends(get_current_user)):
    """Return the caller's cached enriched entity data from the last research run."""
    entities = get_enriched_entities(user.user_id)
    return {
        "status":   "ok",
        "count":    len(entities),
        "entities": entities,
    }


# ── POST /api/profile/research ────────────────────────────────────────────────

class ResearchRequest(BaseModel):
    # Optional override: specific entity names to research.
    # If omitted, all entities from the CALLER's profile are researched.
    entity_names: Optional[list[str]] = None
    # Bypass the web-search result cache AND the ground-truth skip guard,
    # forcing a fresh web+LLM pass for every entity in this request. Default
    # False: normal calls are served from cache where possible (0 ScraperAPI
    # credits on a repeat run) and never overwrite a human-verified record.
    force: bool = False


@router.post("/research", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def trigger_research(req: ResearchRequest, user: CurrentUser = Depends(get_current_user)):
    """
    Run the ResearcherAgent for all profile entities (or a subset).

    This call awaits the full research cycle (~10-30 s depending on entity count).
    Results are persisted to master_profile.json and returned in the response.
    """
    try:
        from backend.agents.researcher import ResearcherAgent, extract_profile_entities

        if req.entity_names:
            entities = [
                {"name": n, "entity_type": "company", "is_high_impact": True}
                for n in req.entity_names
            ]
        else:
            entities = extract_profile_entities(user.user_id)

        if not entities:
            return {"status": "ok", "message": "No entities to research.", "entities": []}

        agent   = ResearcherAgent(user.user_id)
        results = await agent.research(entities, force=req.force)

        # Persist to master profile
        save_enriched_entities([e.as_dict() for e in results], user.user_id)

        logger.info(
            "[profile/research] Completed for user=%s: %d entities researched",
            user.user_id, len(results),
        )
        return {
            "status":   "ok",
            "count":    len(results),
            "entities": [e.as_dict() for e in results],
        }

    except Exception as exc:
        logger.exception("[profile/research] Researcher agent failed")
        raise AppError("ai_failed", status_code=502, detail="Research failed. Please try again shortly.", feature="research")


# ── POST /api/profile/preferences ─────────────────────────────────────────────
# Onboarding: target roles, each with its own seniority level, captured before
# CV upload. Stored in both the per-user profile JSON (role_preferences — read
# by the matching pipeline) and the master_profiles row, so future job scoring
# can use them without a file read.

_SENIORITY_LEVELS: frozenset = frozenset({
    "junior", "entry", "mid", "senior", "lead", "director", "executive",
})


class RoleSeniorityItem(BaseModel):
    role:      str = Field(..., max_length=80)
    # Optional: the onboarding step used to keep "Continue" disabled until
    # every role had a level, so almost every user pressed Skip and saved no
    # roles at all. A role without a level is still a role worth matching on.
    seniority: str = Field("", max_length=40)


class RolePreferencesPayload(BaseModel):
    # Per-role seniority (Phase 8): [{role: "Account Manager", seniority: "mid"}, …]
    roles: List[RoleSeniorityItem] = Field(default_factory=list, max_length=10)


@router.get("/preferences")
async def get_role_preferences(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Return the calling user's saved role/seniority preferences."""
    from backend.services.user_title_terms import cv_needs_reupload

    profile = profile_repository.get_profile_json(user.user_id)
    prefs = (profile.get("role_preferences") or {})
    return {
        "roles":         prefs.get("roles", []),
        "target_titles": prefs.get("target_titles", []),
        # Read from the same profile row — no extra query. Drives the overview
        # prompt asking users whose CV was saved empty to upload it again.
        "cv_unreadable": cv_needs_reupload(profile),
    }


@router.post("/preferences")
async def save_role_preferences(
    body: RolePreferencesPayload,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Persist onboarding role/seniority preferences for the calling user only."""
    from backend.services.llm_validation import sanitize_text

    roles: list[dict] = []
    for item in body.roles:
        role      = sanitize_text(item.role.strip())[:80]
        seniority = sanitize_text(item.seniority.strip().lower())[:40]
        if not role:
            continue
        if seniority and seniority not in _SENIORITY_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"seniority for {role!r} must be one of {sorted(_SENIORITY_LEVELS)}",
            )
        roles.append({"role": role, "seniority": seniority})
    roles = roles[:10]

    target_titles = [r["role"] for r in roles]

    # target_titles: flat list for older consumers; roles: per-role seniority.
    _now = datetime.now(timezone.utc).isoformat()
    with Session(ENGINE) as _sess:
        row, _created = profile_repository.get_or_create(_sess, user.user_id, now=_now)
        mp = dict(row.master_profile or {})
        mp["role_preferences"] = {"target_titles": target_titles, "roles": roles}
        row.master_profile = mp
        row.updated_at     = _now
        profile_repository.save(_sess, row)
        _sess.commit()

    logger.info("[profile/preferences] user=%s roles=%d", user.user_id, len(roles))

    # New roles mean a new title filter — apply it now rather than at the
    # next loop tick (no-op for a user not yet in the pipeline).
    from backend.services.all_jobs_match_service import schedule_refresh_for_user
    schedule_refresh_for_user(user.user_id)
    return {"status": "ok", "roles": roles}


# ── Required details ──────────────────────────────────────────────────────────
# What the product needs from every user before they use it: target roles,
# each with a level, how Hebrew text should refer to them (Hebrew titles are
# gendered: מנהל / מנהלת), and where they live (what job distance is measured
# from). New users answer these during onboarding;
# anyone who skipped them, or signed up before they were asked, is asked once
# at login by the frontend's required-details step, which reads this list.

HEBREW_FORMS = {"m", "f", "n"}   # he / she / neutral wording (מנהל/ת)


def missing_required_details(user_id: str) -> list[str]:
    missing: list[str] = []
    profile = profile_repository.get_profile_json(user_id)
    roles = (profile.get("role_preferences") or {}).get("roles") or []
    if not roles or any(not (r.get("seniority") or "").strip() for r in roles if isinstance(r, dict)):
        missing.append("roles")
    if profile_repository.get_answer(user_id, "cv_hebrew_gender") not in HEBREW_FORMS:
        missing.append("hebrew_form")
    goals = profile.get("career_goals") or {}
    if not goals.get("home_city") and not goals.get("home_abroad"):
        missing.append("home")
    return missing


@router.get("/required")
async def get_required_details(user: CurrentUser = Depends(get_current_user)) -> dict:
    """The required details this user has not given yet (empty when none)."""
    return {"missing": missing_required_details(user.user_id)}


class HebrewFormPayload(BaseModel):
    value: str


@router.post("/hebrew-form")
async def set_hebrew_form(
    body: HebrewFormPayload,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """How Hebrew text refers to the user: "m", "f" or "n" (neutral)."""
    if body.value not in HEBREW_FORMS:
        raise HTTPException(status_code=422, detail=f"value must be one of {sorted(HEBREW_FORMS)}")
    profile_repository.set_answer(user.user_id, "cv_hebrew_gender", body.value)
    return {"status": "ok", "value": body.value}


# ── About you (signup step 2) ─────────────────────────────────────────────────
# What a new user tells us right after creating the account, besides roles:
# gender, where and how they want to work, and whether they are open to a
# career change. Gender sets the Hebrew wording of the CV and of Ariel
# (cv_hebrew_gender); "unspecified" writes masculine, Ron's default, until the
# user asks Ariel for another form. Location and work model are stored in
# career_goals, where Ariel's update_career_goals tool already writes them.

GENDERS          = {"male", "female", "unspecified"}
WORK_MODELS      = {"onsite", "hybrid", "remote", "any"}
CAREER_CHANGE    = {"yes", "maybe", "no"}
REGIONS          = {"Tel Aviv", "Center", "Sharon", "Shfela", "Jerusalem", "Haifa & North", "Be'er Sheva & South"}
_GENDER_TO_FORM  = {"male": "m", "female": "f"}


SEARCH_MODES     = {"radius", "regions"}
# What kind of company the user wants (compared with the companies table's
# culture category; see compute_culture_alignment). Optional: None = never asked.
COMPANY_TYPES    = {"startup", "scaleup", "corporate", "any"}


class AboutPayload(BaseModel):
    gender:           str
    locations:        List[str] = Field(default_factory=list, max_length=len(REGIONS))
    work_environment: str
    career_change:    str
    home_city:        Optional[str] = None
    home_abroad:      Optional[str] = Field(default=None, max_length=80)   # free text, outside Israel
    search_mode:      str = "radius"
    radius_km:        Optional[int] = None    # None = the whole country


def _set_home(goals: dict, home_city: Optional[str], home_abroad: Optional[str]) -> None:
    """A user has one home: in Israel, or free text abroad. Neither given keeps what is there."""
    if home_city is not None:
        goals["home_city"]   = home_city
        goals["home_abroad"] = None
    elif (home_abroad or "").strip():
        goals["home_abroad"] = home_abroad.strip()
        goals["home_city"]   = None


@router.get("/about")
async def get_about(user: CurrentUser = Depends(get_current_user)) -> dict:
    """The calling user's step-2 answers, for prefilling the form."""
    goals = profile_repository.get_profile_json(user.user_id).get("career_goals") or {}
    locations = [l for l in goals.get("preferred_locations") or [] if l in REGIONS]
    return {
        "gender":           profile_repository.get_answer(user.user_id, "gender"),
        "locations":        locations,
        "home_city":        goals.get("home_city"),
        "home_abroad":      goals.get("home_abroad"),
        # Someone who answered before the radius existed picked regions.
        "search_mode":      goals.get("search_mode") or ("regions" if locations else "radius"),
        "radius_km":        goals.get("radius_km"),
        "work_environment": goals.get("work_environment"),
        "career_change":    goals.get("open_to_career_change"),
        "company_type":     goals.get("company_type"),
        "industries_prefer": goals.get("industries_prefer") or [],
        "industries_avoid":  goals.get("industries_avoid") or [],
    }


@router.post("/about")
async def save_about(body: AboutPayload, user: CurrentUser = Depends(get_current_user)) -> dict:
    """Save gender, home city, search range, work model and openness to a career change."""
    if body.gender not in GENDERS:
        raise HTTPException(status_code=422, detail=f"gender must be one of {sorted(GENDERS)}")
    if body.work_environment not in WORK_MODELS:
        raise HTTPException(status_code=422, detail=f"work_environment must be one of {sorted(WORK_MODELS)}")
    if body.career_change not in CAREER_CHANGE:
        raise HTTPException(status_code=422, detail=f"career_change must be one of {sorted(CAREER_CHANGE)}")
    unknown = [l for l in body.locations if l not in REGIONS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown locations: {unknown}")
    if body.home_city is not None and body.home_city not in CITY_BY_NAME:
        raise HTTPException(status_code=422, detail=f"unknown city: {body.home_city}")
    if body.search_mode not in SEARCH_MODES:
        raise HTTPException(status_code=422, detail=f"search_mode must be one of {sorted(SEARCH_MODES)}")
    if body.radius_km is not None and body.radius_km not in RADIUS_OPTIONS_KM:
        raise HTTPException(status_code=422, detail=f"radius_km must be one of {sorted(RADIUS_OPTIONS_KM)}")

    profile_repository.set_answer(user.user_id, "gender", body.gender)
    form = _GENDER_TO_FORM.get(body.gender)
    if form is None:
        # Keep a form the user already chose with Ariel; otherwise masculine.
        current = profile_repository.get_answer(user.user_id, "cv_hebrew_gender")
        form = current if current in HEBREW_FORMS else "m"
    profile_repository.set_answer(user.user_id, "cv_hebrew_gender", form)

    _now = datetime.now(timezone.utc).isoformat()
    with Session(ENGINE) as _sess:
        row, _created = profile_repository.get_or_create(_sess, user.user_id, now=_now)
        mp = dict(row.master_profile or {})
        goals = dict(mp.get("career_goals") or {})
        goals["preferred_locations"]   = list(dict.fromkeys(body.locations)) if body.search_mode == "regions" else []
        goals["search_mode"]           = body.search_mode
        goals["radius_km"]             = body.radius_km if body.search_mode == "radius" else None
        _set_home(goals, body.home_city, body.home_abroad)
        goals["work_environment"]      = body.work_environment
        goals["open_to_career_change"] = body.career_change
        mp["career_goals"] = goals
        row.master_profile = mp
        row.updated_at     = _now
        profile_repository.save(_sess, row)
        _sess.commit()

    logger.info("[profile/about] user=%s gender=%s form=%s", user.user_id, body.gender, form)
    return {"status": "ok", "hebrew_form": form}


class CompanyPrefsPayload(BaseModel):
    company_type:      str
    industries_prefer: List[str] = Field(default_factory=list, max_length=len(GROUPS))
    industries_avoid:  List[str] = Field(default_factory=list, max_length=len(GROUPS))


@router.post("/company-preferences")
async def save_company_preferences(
    body: CompanyPrefsPayload,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """What kind of company, and which industries to prefer or avoid.

    Read by the match score's culture fit (±5 points at most, never below a
    prior employer's score). Industries in both lists count as avoided only.
    """
    if body.company_type not in COMPANY_TYPES:
        raise HTTPException(status_code=422, detail=f"company_type must be one of {sorted(COMPANY_TYPES)}")
    unknown = [g for g in [*body.industries_prefer, *body.industries_avoid] if g not in GROUPS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown industries: {unknown}")
    avoid  = clean_industries(body.industries_avoid)
    prefer = [g for g in clean_industries(body.industries_prefer) if g not in avoid]

    _now = datetime.now(timezone.utc).isoformat()
    with Session(ENGINE) as _sess:
        row, _created = profile_repository.get_or_create(_sess, user.user_id, now=_now)
        mp = dict(row.master_profile or {})
        goals = dict(mp.get("career_goals") or {})
        goals["company_type"]      = body.company_type
        goals["industries_prefer"] = prefer
        goals["industries_avoid"]  = avoid
        mp["career_goals"] = goals
        row.master_profile = mp
        row.updated_at     = _now
        profile_repository.save(_sess, row)
        _sess.commit()

    logger.info("[profile/company-preferences] user=%s type=%s prefer=%d avoid=%d",
                user.user_id, body.company_type, len(prefer), len(avoid))
    return {"status": "ok", "company_type": body.company_type,
            "industries_prefer": prefer, "industries_avoid": avoid}


class HomePayload(BaseModel):
    home_city:   Optional[str] = None
    home_abroad: Optional[str] = Field(default=None, max_length=80)


@router.post("/home")
async def save_home(body: HomePayload, user: CurrentUser = Depends(get_current_user)) -> dict:
    """Where the user lives, alone: for the required-details step at login."""
    if body.home_city is not None and body.home_city not in CITY_BY_NAME:
        raise HTTPException(status_code=422, detail=f"unknown city: {body.home_city}")
    if body.home_city is None and not (body.home_abroad or "").strip():
        raise HTTPException(status_code=422, detail="home_city or home_abroad is required")

    _now = datetime.now(timezone.utc).isoformat()
    with Session(ENGINE) as _sess:
        row, _created = profile_repository.get_or_create(_sess, user.user_id, now=_now)
        mp = dict(row.master_profile or {})
        goals = dict(mp.get("career_goals") or {})
        _set_home(goals, body.home_city, body.home_abroad)
        mp["career_goals"] = goals
        row.master_profile = mp
        row.updated_at     = _now
        profile_repository.save(_sess, row)
        _sess.commit()
    return {"status": "ok"}


# ── POST /api/profile/linkedin-import ─────────────────────────────────────────
# Phase 8 stub: accepts a LinkedIn profile URL and returns a mock success after
# a short delay. Real scraping is intentionally NOT implemented (LinkedIn's
# anti-bot protections); this endpoint exists so the onboarding UI flow is
# complete end-to-end and the URL is stored for the future integration.

class LinkedInImportPayload(BaseModel):
    linkedin_url: str = Field(..., max_length=300)


@router.post("/onboarding/complete")
async def complete_onboarding(user: CurrentUser = Depends(get_current_user)) -> dict:
    """
    Mark the calling user's onboarding complete, admitting them to the
    background matching pipeline.

    Called by the onboarding wizard when the user finishes intake. Before this
    existed the wizard only set `profile_completed` in Supabase auth metadata,
    which the pipeline never reads, so finishing onboarding left a user in an
    empty dashboard indefinitely — see profile_repository.mark_onboarding_complete.

    Scoped to the authenticated user and idempotent: a repeat call is a no-op,
    so a retried request or a double-submitted wizard cannot do any harm.
    """
    changed = profile_repository.mark_onboarding_complete(user.user_id)
    logger.info(
        "[profile/onboarding/complete] user=%s %s",
        user.user_id, "marked complete" if changed else "already complete",
    )
    return {"status": "complete", "changed": changed}


@router.post("/linkedin-import")
async def linkedin_import(
    body: LinkedInImportPayload,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """
    Mock LinkedIn import (stub). Validates the URL shape, stores it on the
    user's profile for the future real integration, sleeps ~2 s to simulate
    processing, and returns a mock success. No scraping is performed.
    """
    import asyncio
    import re as _re

    from backend.services.llm_validation import sanitize_text
    from backend.services.user_profile_store import load as user_load, save as user_save

    url = sanitize_text(body.linkedin_url.strip())[:300]
    if not _re.match(r"^https?://(www\.)?linkedin\.com/in/[A-Za-z0-9_%\-\.]+/?$", url):
        raise AppError("invalid_linkedin_url",
            status_code=422,
            detail="Please provide a valid LinkedIn profile URL (https://www.linkedin.com/in/your-name).",
        )

    # Persist the URL now so the future real importer can pick it up.
    profile = user_load(user.user_id)
    profile.setdefault("personal", {})["linkedin_url"] = url
    user_save(user.user_id, profile)

    await asyncio.sleep(2)   # simulate processing; real import replaces this

    logger.info("[profile/linkedin-import] user=%s url=%s (stub)", user.user_id, url)
    return {
        "status":   "ok",
        "imported": False,   # stub — no data was actually scraped
        "message":  "LinkedIn profile saved. Full import is coming soon — meanwhile your CV powers the profile.",
    }


# ── POST /api/profile/cv-upload ──────────────────────────────────────────────

_CV_MAX_BYTES = 10 * 1024 * 1024   # 10 MB per file
_CV_MAX_FILES = 10

# ── File-content signature check (shared by cv-upload and interview/upload) ──
# A file extension is trivially spoofable (rename anything.exe to cv.pdf), so
# every upload additionally checks the real file signature (magic bytes)
# before the content is handed to a parser. This is defense in depth, not a
# guarantee of a "safe" file — the parsers themselves (PyMuPDF/
# python-docx) already fail closed (return empty text / an "unreadable" result) on
# malformed content, this just avoids handing obviously-mismatched content to
# them at all.
_FILE_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "pdf":  (b"%PDF-",),   # searched in the first 1 KB — see _content_matches_extension
    "docx": (b"PK\x03\x04",),   # OOXML files are ZIP containers
    "png":  (b"\x89PNG\r\n\x1a\n",),
    "jpg":  (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "webp": (b"RIFF",),        # full check would also need "WEBP" at offset 8
}


def _content_matches_extension(content: bytes, ext: str) -> bool:
    """
    True if content's magic bytes match what `ext` claims, or if `ext` isn't
    one we have a signature for (fail open for unknown-but-already-rejected
    extensions — the caller's own extension allow-list is the real gate).
    """
    signatures = _FILE_SIGNATURES.get(ext.lower())
    if not signatures:
        return True
    if ext.lower() == "pdf":
        # The PDF spec allows the header anywhere in the first 1024 bytes, and
        # some generators (and email/Drive downloads) put bytes before it.
        # Requiring it at offset 0 rejected valid CVs as "not a PDF".
        return b"%PDF-" in content[:1024]
    return any(content.startswith(sig) for sig in signatures)


def _cv_claims_to_parsed_entities(cv_claims: dict) -> list[dict]:
    """
    Convert aggregated cv_claims into the ``parsed_entities`` format consumed
    by ProfileUpdateService.ingest_cv_parse().

    Mapping
    -------
    skill_details → entity_type='skill', name=name, plus proficiency_level/
                    years_of_experience/last_used_year when the extraction
                    LLM supplied them (JOB-138: global skills taxonomy).
    skills        → entity_type='skill', name=skill_str, no metadata — the
                    plain-string fallback for any skill skill_details didn't
                    cover (or when the LLM only emitted the flat list).
    domains       → entity_type='domain', name=domain_str
    experiences   → entity_type='experience', name="{role} at {company}"
                    raw_content = experience summary (≤ 500 chars)

    Traits are excluded — they can only be established through behavioral
    probes (STAR interviews), not inferred from a CV.
    """
    entities: list[dict] = []
    covered_skill_names: set[str] = set()

    for detail in cv_claims.get("skill_details", []):
        if not isinstance(detail, dict):
            continue
        name = str(detail.get("name") or "").strip()
        if not name:
            continue
        covered_skill_names.add(name.lower())
        entities.append({
            "entity_type":         "skill",
            "name":                name,
            "raw_content":         "",
            "proficiency_level":   str(detail.get("proficiency_level") or "").strip().lower() or None,
            "years_of_experience": detail.get("years_of_experience"),
            "last_used_year":      detail.get("last_used_year"),
        })

    for skill in cv_claims.get("skills", []):
        if isinstance(skill, str) and skill.strip() and skill.strip().lower() not in covered_skill_names:
            entities.append({
                "entity_type": "skill",
                "name":        skill.strip(),
                "raw_content": "",
            })

    for domain in cv_claims.get("domains", []):
        if isinstance(domain, str) and domain.strip():
            entities.append({
                "entity_type": "domain",
                "name":        domain.strip(),
                "raw_content": "",
            })

    for exp in cv_claims.get("experiences", []):
        if not isinstance(exp, dict):
            continue
        role    = (exp.get("role")    or "").strip()
        company = (exp.get("company") or "").strip()
        summary = (exp.get("summary") or "").strip()
        if not role:
            continue
        name = f"{role} at {company}" if company else role
        entities.append({
            "entity_type": "experience",
            "name":        name[:200],          # cap entity name length
            "raw_content": summary[:500],       # cap evidence excerpt length
        })

    return entities


def _cv_error(status_code: int, code: str, message: str) -> None:
    """
    Raise an upload error the frontend can translate.

    `code` is stable and machine-readable; `message` is an English fallback.
    The UI shows its own localised text per code — Hebrew users were seeing
    raw English server strings (or nothing) when an upload failed.
    """
    raise HTTPException(status_code=status_code, detail={"code": code, "message": message})


async def _extract_cv_texts(
    files: List[UploadFile], *, user_id: str, defer_ocr: bool = False,
) -> tuple[list[str], list[str], list[str], list[tuple[str, bytes]]]:
    """
    Validate the uploads and extract their text. Raises a coded 422 if none is usable.

    A PDF with no extractable text (a scan, or a design-tool export with text
    as shapes) goes to LLM OCR. With defer_ocr it is returned in the 4th
    element for the caller's background task to transcribe — OCR takes 10-30s,
    too long to hold the request open behind the Vercel proxy. Without it, OCR
    runs inline.
    """
    from backend.services.cv_aggregator_service import extract_text, ocr_pdf

    if not files:
        _cv_error(422, "no_files", "At least one file is required.")
    if len(files) > _CV_MAX_FILES:
        _cv_error(422, "too_many_files", f"Too many files. Maximum is {_CV_MAX_FILES} per upload.")

    texts: list[str]     = []
    processed: list[str] = []
    errors: list[str]    = []
    reasons: list[str]   = []
    needs_ocr: list[tuple[str, bytes]] = []

    for upload in files:
        fname = upload.filename or "upload"
        ext   = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
        if ext not in ("pdf", "docx"):
            errors.append(f"{fname}: unsupported format (PDF or DOCX only)")
            reasons.append("unsupported_format")
            continue

        content = await upload.read()
        if len(content) > _CV_MAX_BYTES:
            errors.append(f"{fname}: file too large (max 10 MB)")
            reasons.append("too_large")
            continue
        if not _content_matches_extension(content, ext):
            errors.append(f"{fname}: file content does not match its .{ext} extension")
            reasons.append("unsupported_format")
            continue

        text = extract_text(content, fname)
        if not text.strip() and ext == "pdf":
            if defer_ocr:
                needs_ocr.append((fname, content))
                continue
            text = await ocr_pdf(content, fname, user_id)
        if not text.strip():
            errors.append(f"{fname}: could not extract text")
            reasons.append("no_text")
            continue

        texts.append(text)
        processed.append(fname)

    if not texts and not needs_ocr:
        # One code for the whole request. With a single file — the normal
        # case — it is exactly that file's reason. "no_text" almost always
        # means a scanned PDF (an image of a page, no text layer).
        code = reasons[0] if len(set(reasons)) == 1 else "no_text"
        logger.warning("[profile/cv-upload] no usable text: code=%s errors=%s", code, errors)
        _cv_error(422, code, "No readable text could be extracted. " + " | ".join(errors))

    return texts, processed, errors, needs_ocr


async def _ingest_cv_full(
    texts: list[str], processed: list[str], errors: list[str], user_id: str,
) -> dict:
    """Mode A: aggregate the CV via the LLM, persist it and update the Confidence Matrix."""
    from backend.services.cv_aggregator_service import (
        CvAggregationError, aggregate_cv_claims, claims_have_cv_content,
    )
    # ── Mode A: Full CV ingestion pipeline ────────────────────────────────────

    # Phase 2: Aggregate via LLM. Both failure modes stop here, BEFORE
    # anything is persisted — writing an empty extraction would replace a
    # user's existing CV data with nothing while reporting success.
    try:
        cv_claims = await aggregate_cv_claims(texts, user_id=user_id)
    except CvAggregationError:
        _cv_error(
            503, "llm_unavailable",
            "We couldn't read your CV right now. Please try again in a minute.",
        )
    if not claims_have_cv_content(cv_claims):
        logger.warning(
            "[profile/cv-upload] no CV content found: user=%s files=%s",
            user_id, processed,
        )
        _cv_error(
            422, "not_a_cv",
            "This file doesn't look like a CV — we couldn't find any work "
            "experience, skills or education in it.",
        )

    # Phase 3: Persist cv_claims to the profile (cv_data)
    _now = datetime.now(timezone.utc).isoformat()
    parsed_personal = cv_claims.get("personal") or {}
    with Session(ENGINE) as _sess:
        row, _created = profile_repository.get_or_create(_sess, user_id, now=_now)
        mp = dict(row.master_profile or {})
        mp["cv_data"] = cv_claims
        mp["cv_imported_at"] = _now
        # Top-level onboarding `personal` block — same fill-blanks-only rule
        # as the metrics_doc merge below, and the same key names get_profile()
        # reads (name/phone/linkedin, not full_name/linkedin_url).
        existing_personal = mp.get("personal")
        if not isinstance(existing_personal, dict):
            existing_personal = {}
        for src, dst in (
            ("full_name", "name"), ("phone", "phone"), ("email", "email"),
            ("linkedin_url", "linkedin"), ("location", "location"),
        ):
            value = str(parsed_personal.get(src, "") or "").strip()
            if value and not str(existing_personal.get(dst, "") or "").strip():
                existing_personal[dst] = value
        if existing_personal:
            mp["personal"] = existing_personal
        row.master_profile = mp
        row.updated_at = _now
        profile_repository.save(_sess, row)
        _sess.commit()

    # metrics_doc["personal"] — the other place get_profile() looks for
    # contact details. Non-fatal: a CV whose contact block failed to merge is
    # still a successfully imported CV.
    try:
        merge_parsed_contact(parsed_personal, user_id)
    except Exception as exc:
        logger.warning("[cv-upload] contact merge failed (non-fatal): %s", exc)

    # Phase 4: Ingest entities into the Confidence Matrix
    parsed_entities = _cv_claims_to_parsed_entities(cv_claims)
    svc = ProfileUpdateService(ENGINE)
    entity_ids: list[str] = []
    ingestion_error: Optional[str] = None

    if parsed_entities:
        try:
            entity_ids = svc.ingest_cv_parse(user_id, parsed_entities)
        except Exception as exc:
            # Entity ingestion failure must NOT roll back the cv_claims persist —
            # the profile data is still valuable.  Log and surface as a warning.
            ingestion_error = str(exc)
            logger.exception(
                "[profile/cv-upload] ingest_cv_parse failed for user=%s",
                user_id,
            )

    # Phase 5: Recompute overall trust score + its three-pillar breakdown.
    # Compute both from the SAME familiarity call so any consumer of this
    # endpoint receives the breakdown alongside the overall score — never an
    # overall value with a missing score_breakdown (the Phase 33 bug).
    familiarity = svc.compute_profile_familiarity(user_id)
    overall_trust_score = familiarity["overall"]

    logger.info(
        "[profile/cv-upload] Mode A complete: user=%s  files=%s  "
        "skills=%d  domains=%d  experiences=%d  "
        "entities_ingested=%d  overall_score=%.1f",
        user_id,
        processed,
        len(cv_claims.get("skills", [])),
        len(cv_claims.get("domains", [])),
        len(cv_claims.get("experiences", [])),
        len(entity_ids),
        overall_trust_score,
    )

    response: dict = {
        "status":              "ok",
        "mode":                "full_ingestion",
        "processed":           processed,
        "errors":              errors,
        "cv_claims":           cv_claims,
        "entities_ingested":   len(entity_ids),
        "overall_trust_score": overall_trust_score,
        "score_breakdown": {
            "breadth": familiarity["breadth"],
            "depth":   familiarity["depth"],
            "context": familiarity["context"],
        },
    }
    if ingestion_error:
        response["ingestion_warning"] = ingestion_error

    # A user with a parsed CV is ready for the matching pipeline, whichever
    # screen they uploaded from. Before this, only the onboarding wizard's
    # last step admitted them — a CV uploaded from the profile page left the
    # user out of the background matcher indefinitely. Non-fatal: the CV is
    # already saved, and the wizard path still marks completion itself.
    try:
        profile_repository.mark_onboarding_complete(user_id)
    except Exception:
        logger.exception("[profile/cv-upload] mark_onboarding_complete failed for user=%s", user_id)

    # A new CV can change the user's title filter (when they picked no roles,
    # it is derived from the CV) — match against it now.
    from backend.services.all_jobs_match_service import schedule_refresh_for_user
    schedule_refresh_for_user(user_id)

    return response


@router.post("/cv-upload", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def upload_cv_files(
    files:     List[UploadFile]  = File(..., description="One or more CV files (PDF or DOCX)"),
    entity_id: Optional[str]     = Form(None, description=(
        "When set, treat this as a targeted evidence re-upload for a specific "
        "profile entity (used by ManualReviewModal). Skips full-pipeline ingestion."
    )),
    user:      CurrentUser       = Depends(get_current_user),
):
    """
    Two-mode CV upload endpoint:

    **Mode A — full CV ingestion** (entity_id absent):
      1. Extract text from every uploaded PDF / DOCX.
      2. Aggregate and de-duplicate via LLM → cv_claims.
      3. Persist cv_claims to the user's profile JSON + master_profiles table.
      4. Convert cv_claims to parsed_entities and call
         ProfileUpdateService.ingest_cv_parse() to populate profile_entities
         and evidence_records with source_type='cv_parse'.
      5. Return the cv_claims object + ingestion summary.

    **Mode B — targeted evidence re-upload** (entity_id present):
      Used by ManualReviewModal when the user re-submits a certificate or CV
      to add positive evidence for a specific flagged entity.
      1. Extract text from the single uploaded file.
      2. Append one cv_parse evidence record for the given entity_id.
      3. Recompute the entity's confidence score.
      Returns the updated confidence score.
    """
    texts, processed, errors, _ = await _extract_cv_texts(files, user_id=user.user_id)

    # ── Mode B: Targeted evidence re-upload for a specific entity ─────────────
    if entity_id:
        from sqlalchemy import text as sql_text
        combined_text = "\n\n".join(texts)
        svc = ProfileUpdateService(ENGINE)
        try:
            with ENGINE.begin() as conn:
                # Verify entity belongs to this user
                row = conn.execute(
                    sql_text(
                        "SELECT entity_id, name FROM profile_entities "
                        "WHERE entity_id = :eid AND user_id = :uid"
                    ),
                    {"eid": entity_id, "uid": user.user_id},
                ).fetchone()
                if not row:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Entity {entity_id!r} not found for this user.",
                    )
                entity_name = row[1]

                ev_id = str(__import__("uuid").uuid4())
                # NOTE: never re-import datetime locally here — a function-local
                # `from datetime import datetime` makes `datetime` a local for
                # the WHOLE function, so Mode A (which skips this branch) would
                # crash with UnboundLocalError at its own datetime.now() call.
                # The module-level import (top of file) is the one to use.
                now   = datetime.now(timezone.utc).isoformat()
                from backend.services.confidence_math import BASE_WEIGHTS
                conn.execute(
                    sql_text("""
                        INSERT INTO evidence_records
                            (evidence_id, entity_id, user_id, source_type,
                             base_weight, raw_content, verified_at)
                        VALUES
                            (:evid, :eid, :uid, 'cv_parse', :w, :raw, :now)
                    """),
                    {
                        "evid": ev_id,
                        "eid":  entity_id,
                        "uid":  user.user_id,
                        "w":    BASE_WEIGHTS["cv_parse"],
                        "raw":  combined_text[:500],
                        "now":  now,
                    },
                )
                new_score = svc._recompute_and_persist(
                    conn, entity_id, user.user_id,
                    trigger_source="cv_parse",
                    new_evidence_id=ev_id,
                    note=f"Evidence re-upload for {entity_name}",
                )

            logger.info(
                "[profile/cv-upload] Mode B: user=%s entity=%s new_score=%.1f",
                user.user_id, entity_id, new_score,
            )
            return {
                "status":        "ok",
                "mode":          "evidence_reupload",
                "entity_id":     entity_id,
                "new_confidence": new_score,
                "processed":     processed,
                "errors":        errors,
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[profile/cv-upload] Mode B failed for entity=%s", entity_id)
            raise HTTPException(
                status_code=500,
                detail="Evidence upload failed. Please try again shortly.",
            ) from exc

    return await _ingest_cv_full(texts, processed, errors, user.user_id)


# ── POST /api/profile/cv-upload/start + GET /cv-upload/status/{task_id} ──────
#
# Full ingestion is one LLM call plus persistence — 20-60s normally, longer
# when Gemini 503s and the call falls back to Anthropic. That is the same
# window in which the Vercel gateway drops a proxied /api/* request (see the
# /tailor/start comment in resumes.py: `experimental.proxyTimeout` is ignored
# in production). The backend would finish and log "Mode A complete" while
# the user saw a failed upload — and uploaded again.
#
# So the slow part is detached. Start validates and extracts text inside the
# request (fast, and an unreadable file must come back as an immediate 422
# the user can act on), then runs ingestion as a task the client polls.
# In-memory for the same reasons as the tailor tasks: one instance, and the
# result is persisted by ingestion itself, so a lost task loses no data.

_CV_TASK_TTL_S = 1800
_CV_TASKS: dict[str, dict] = {}


def _reap_cv_tasks() -> None:
    now = time.time()
    for tid in [t for t, v in _CV_TASKS.items() if now - v["updated_at"] > _CV_TASK_TTL_S]:
        _CV_TASKS.pop(tid, None)


@router.post("/cv-upload/start", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def start_cv_upload(
    files: List[UploadFile] = File(..., description="One or more CV files (PDF or DOCX)"),
    user:  CurrentUser      = Depends(get_current_user),
):
    """Validate + extract now; run OCR (if needed) and full ingestion in the background."""
    texts, processed, errors, needs_ocr = await _extract_cv_texts(
        files, user_id=user.user_id, defer_ocr=True,
    )

    _reap_cv_tasks()
    task_id = str(uuid.uuid4())
    _CV_TASKS[task_id] = {
        "status":     "pending",
        # Reported to the client so the upload screen can say what is
        # happening rather than spin silently for up to a minute.
        "stage":      "reading" if needs_ocr else "analyzing",
        "user_id":    user.user_id,
        "result":     None,
        "detail":     None,
        "created_at": time.time(),
        "updated_at": time.time(),
    }

    async def _run() -> None:
        try:
            if needs_ocr:
                from backend.services.cv_aggregator_service import ocr_pdf
                for fname, content in needs_ocr:
                    text = await ocr_pdf(content, fname, user.user_id)
                    if text:
                        texts.append(text)
                        processed.append(fname)
                    else:
                        errors.append(f"{fname}: could not extract text")
                if not texts:
                    _cv_error(422, "no_text", "No readable text could be extracted. " + " | ".join(errors))
                _CV_TASKS[task_id]["stage"] = "analyzing"
            result = await _ingest_cv_full(texts, processed, errors, user.user_id)
            _CV_TASKS[task_id].update(status="done", result=result)
        except HTTPException as exc:
            _CV_TASKS[task_id].update(
                status="error", detail=exc.detail, status_code=exc.status_code,
            )
        except Exception:
            logger.exception("[profile/cv-upload/start] task %s failed", task_id)
            _CV_TASKS[task_id].update(
                status="error",
                detail={"code": "failed", "message": "CV processing failed. Please try again."},
                status_code=500,
            )
        finally:
            _CV_TASKS[task_id]["updated_at"] = time.time()
            _CV_TASKS[task_id].pop("_task", None)

    # Strong reference — asyncio holds only a weak one (see resumes.py).
    _CV_TASKS[task_id]["_task"] = asyncio.create_task(_run())
    logger.info("[profile/cv-upload/start] task=%s user=%s files=%s", task_id, user.user_id, processed)
    return {"task_id": task_id, "status": "pending"}


@router.get("/cv-upload/status/{task_id}")
async def get_cv_upload_status(task_id: str, user: CurrentUser = Depends(get_current_user)):
    """Poll an ingestion task. Readable only by the user who started it."""
    task = _CV_TASKS.get(task_id)
    if task is None or task["user_id"] != user.user_id:
        raise AppError("task_expired", status_code=404, detail="Unknown or expired task.")
    if task["status"] == "done":
        return {"status": "done", "result": task["result"]}
    if task["status"] == "error":
        return {"status": "error", "detail": task["detail"], "status_code": task.get("status_code", 500)}
    return {
        "status":    "pending",
        "stage":     task.get("stage", "analyzing"),
        "elapsed_s": round(time.time() - task["created_at"], 1),
    }


# ── GET /api/profile/{user_id}/trust-score ────────────────────────────────────
#
# Human-readable source_type labels used in trust_breakdown entries.
_SOURCE_LABELS: dict[str, str] = {
    "cv_parse":                 "CV Parse",
    "self_assertion":           "Self-Assertion",
    "contextual_reinforcement": "Contextual Mention",
    "certification":            "Certification",
    "portfolio":                "Portfolio",
    "conversation_star":        "STAR Behavioral Probe",
    "negative_flag":            "Negative Flag",
}


@router.get("/{user_id}/trust-score")
def get_trust_score(
    user_id:  str,
    sort_by:  str = Query("score_desc", description="score_desc | needs_verification | category"),
    top_n:    int = Query(0, ge=0, description="Return only the top N entities (0 = all)"),
    user:     CurrentUser = Depends(get_current_user),
):
    """
    Return the full Confidence Matrix for a user, including per-entity evidence
    breakdowns and the weighted overall trust score.

    Access control
    --------------
    Users may only fetch their own trust score.  Attempting to access another
    user's data returns HTTP 403.

    Empty-profile guard
    -------------------
    A user with zero entities receives HTTP 200 with overall_trust_score=0.0
    and empty lists — never a 500.

    Response shape
    --------------
    Matches the TrustScoreResponse interface in apiTypes.ts:
    {
        user_id:              str,
        overall_trust_score:  float,          # extra field: weighted composite
        entities:             [TrustProfileEntity],
        category_averages:    {skill, trait, domain, experience},
        fetched_at:           ISO-8601 str,
    }

    Each TrustProfileEntity.trust_breakdown entry contains non-hard-expired
    evidence records ordered by verified_at DESC (freshest first).
    """
    # ── Access control ────────────────────────────────────────────────────────
    if user.user_id != user_id:
        raise HTTPException(
            status_code=403,
            detail="You may only access your own trust score.",
        )

    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        # Single session for the whole request so the entity list and every
        # entity's evidence are read from one consistent snapshot, and so the
        # loop below doesn't open a new DB connection per entity.
        #
        # AUTOCOMMIT is set on this one connection only (not the global
        # engine) — both queries below are plain SELECTs with no write and
        # no cross-statement snapshot requirement beyond "read within this
        # one request", same reasoning as backend/api/routes/analytics.py's
        # analytics_summary(). Measured against a real 160-entity profile:
        # ~215ms average saved, 6/6 wins across interleaved A/B trials,
        # byte-for-byte identical entity/evidence output.
        with ENGINE.connect().execution_options(isolation_level="AUTOCOMMIT") as conn, \
                Session(bind=conn) as db:
            # ── 1. Load all profile entities for this user ────────────────────
            entity_rows = profile_entity_repository.get_all_for_user(user_id, session=db)

            # ── 2. Batch-load every entity's non-expired evidence in ONE query ─
            # (not one query per entity — that N+1 pattern took 18-30s for a
            # 160-entity profile, each entity a separate round-trip to the
            # remote Postgres; see evidence_repository.get_active_for_entities()).
            entity_ids = [ent.entity_id for ent in entity_rows]
            evidence_by_entity = evidence_repository.get_active_for_entities(entity_ids, now_iso, session=db)

        return build_trust_score_response(user_id, entity_rows, evidence_by_entity, now_iso, sort_by, top_n)

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[profile/trust-score] Unexpected error for user=%s", user_id)
        raise HTTPException(
            status_code=500,
            detail="Trust score fetch failed. Please try again shortly.",
        ) from exc


def build_trust_score_response(
    user_id: str,
    entity_rows,
    evidence_by_entity: dict,
    now_iso: str,
    sort_by: str = "score_desc",
    top_n: int = 0,
) -> dict:
    """
    Build the trust-score response dict from already-loaded entity_rows
    (profile_entity_repository.get_all_for_user()'s ProfileEntity list) +
    evidence_by_entity (evidence_repository.get_active_for_entities()'s
    dict). Pulled out of get_trust_score() so dashboard.py's aggregated
    endpoint can reuse this exact computation against data it loaded itself
    (shared session), instead of calling the HTTP route internally.
    """
    result_entities = []
    category_scores: dict[str, list[float]] = {
        "skill": [], "trait": [], "domain": [], "experience": [],
    }

    for ent in entity_rows:
        evidence_rows = evidence_by_entity[ent.entity_id]

        trust_breakdown = [
            {
                "evidence_id":   ev.evidence_id,
                "source_type":   ev.source_type,
                "source_label":  _SOURCE_LABELS.get(ev.source_type, ev.source_type),
                "verified_at":   ev.verified_at,
                "raw_content":   ev.raw_content,
                "base_weight":   ev.base_weight,
                "is_ai_assisted": ev.is_ai_assisted,
            }
            for ev in evidence_rows
        ]

        # Re-compute decoupled score from live evidence to get the
        # dynamic multiplier and evidence count for UI transparency.
        ev_typed: list[EvidenceRow] = [
            {
                "source_type":    ev.source_type,
                "base_weight":    float(ev.base_weight),
                "verified_at":    _parse_ev_dt(ev.verified_at),
                "is_ai_assisted": ev.is_ai_assisted,
            }
            for ev in evidence_rows
        ]
        dscore = compute_decoupled_score(ev_typed)

        result_entities.append({
            "entity_id":               ent.entity_id,
            "name":                    ent.name,
            "entity_type":             ent.entity_type,
            # Profession-neutral area (Technical / Leadership / Data / ...),
            # the same classification the radar uses, so the capabilities
            # list can group a long CV into a few readable areas.
            "category":                resolve_category(ent.normalized_name or "", ent.entity_type or "skill", ent.name or ""),
            "confidence_score":        ent.confidence_score,
            "verification_status":     ent.verification_status,
            "manual_review_required":  ent.manual_review_required,
            "skill_tier":              ent.skill_tier,
            "architecture_confidence": ent.architecture_confidence,
            "syntax_confidence":       ent.syntax_confidence,
            "verification_level":      ent.verification_level,
            "evidence_multiplier":     dscore.evidence_multiplier,
            "evidence_count":          dscore.evidence_count,
            "trust_breakdown":         trust_breakdown,
        })

        # Accumulate for category averages
        if ent.entity_type in category_scores:
            category_scores[ent.entity_type].append(ent.confidence_score)

    # ── 2b. Sort and slice entities ───────────────────────────────────────
    if sort_by == "needs_verification":
        result_entities.sort(
            key=lambda e: (
                0 if e["verification_level"] in ("UNVERIFIED", "ORCHESTRATION_ONLY") else 1,
                -e["confidence_score"],
            )
        )
    elif sort_by == "category":
        result_entities.sort(key=lambda e: (e["entity_type"], -e["confidence_score"]))
    else:  # score_desc (default)
        result_entities.sort(key=lambda e: -e["confidence_score"])

    if top_n > 0:
        result_entities = result_entities[:top_n]

    # ── 3. Compute category averages (0.0 when no entities in category) ──
    def _avg(scores: list[float]) -> float:
        return round(sum(scores) / len(scores), 1) if scores else 0.0

    category_averages = {
        "skill":      _avg(category_scores["skill"]),
        "trait":      _avg(category_scores["trait"]),
        "domain":     _avg(category_scores["domain"]),
        "experience": _avg(category_scores["experience"]),
    }

    # ── 4. Holistic Familiarity score + three-pillar breakdown ────────────
    # From the already-loaded entity_rows — NOT a fresh profile_entities
    # query. compute_profile_familiarity() would re-run the exact same
    # `WHERE user_id = :uid` query this function's caller already ran to get
    # entity_rows in the first place; that redundant round trip (its own
    # connection) was ~850ms for a 160-entity profile.
    svc = ProfileUpdateService(ENGINE)
    familiarity = svc.compute_profile_familiarity_from_entities(entity_rows, user_id)
    overall_trust_score = familiarity["overall"]

    logger.info(
        "[profile/trust-score] user=%s  entities=%d  overall=%.1f "
        "(breadth=%.1f depth=%.1f context=%.1f)",
        user_id, len(result_entities), overall_trust_score,
        familiarity["breadth"], familiarity["depth"], familiarity["context"],
    )

    return {
        "user_id":             user_id,
        "overall_trust_score": overall_trust_score,
        # Three-pillar breakdown of the Holistic Familiarity score so the UI
        # can show WHY the score is what it is (Phase 32). Maxes: breadth 40,
        # depth 40, context 20.
        "score_breakdown": {
            "breadth": familiarity["breadth"],
            "depth":   familiarity["depth"],
            "context": familiarity["context"],
            "identity": familiarity.get("identity"),
        },
        "entities":            result_entities,
        "category_averages":   category_averages,
        "fetched_at":          now_iso,
    }


# ── POST /api/profile/{user_id}/force-recalculate ─────────────────────────────
#
# Overwrites stale confidence_score, architecture_confidence, syntax_confidence,
# and verification_level for EVERY entity belonging to user_id by re-running
# compute_decoupled_score() against the live evidence ledger.
#
# This is necessary when the scoring formula changes (e.g. dynamic multiplier)
# because _recompute_and_persist() only runs when NEW evidence is ingested —
# existing entities keep their old persisted value until explicitly recalculated.
#
# Access: users may only recalculate their own profile.

@router.post("/{user_id}/force-recalculate")
def force_recalculate(
    user_id: str,
    user:    CurrentUser = Depends(get_current_user),
):
    """
    Re-run compute_decoupled_score() for every profile entity and persist the
    results, overwriting any stale values left from a previous scoring version.

    Returns a summary: how many entities were recalculated and their new scores.
    """
    if user.user_id != user_id:
        raise HTTPException(status_code=403, detail="You may only recalculate your own profile.")

    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        with Session(ENGINE) as db:
            raw_count = db.query(ProfileEntityRow).filter(ProfileEntityRow.user_id == user_id).count()
            print(f"=== DEBUG FORCE_RECALC: Raw DB entity count for this user = {raw_count} ===")

            entity_rows: list[ProfileEntityRow] = (
                db.query(ProfileEntityRow)
                .filter(ProfileEntityRow.user_id == user_id)
                .all()
            )

            if not entity_rows:
                return {"recalculated": 0, "entities": []}

            # Batch-load every entity's evidence in ONE query instead of one
            # query per entity — see get_active_for_entities()'s docstring.
            entity_ids = [ent.entity_id for ent in entity_rows]
            evidence_by_entity = evidence_repository.get_active_for_entities(entity_ids, now_iso, session=db)

            results = []
            for ent in entity_rows:
                print(f"=== DEBUG FORCE_RECALC: Processing entity {ent.entity_id} ===")
                evidence_rows = evidence_by_entity[ent.entity_id]

                ev_typed: list[EvidenceRow] = [
                    {
                        "source_type":    ev.source_type,
                        "base_weight":    float(ev.base_weight),
                        "verified_at":    _parse_ev_dt(ev.verified_at),
                        "is_ai_assisted": ev.is_ai_assisted,
                    }
                    for ev in evidence_rows
                ]

                dscore = compute_decoupled_score(ev_typed)
                new_status = verification_status(dscore.final_score)

                pos_ev = [e for e in ev_typed if e["base_weight"] >= 0]
                new_tier = (
                    "System_Orchestration"
                    if pos_ev and all(e["is_ai_assisted"] for e in pos_ev)
                    else "Core_Mastery" if pos_ev else None
                )

                ent.confidence_score        = dscore.final_score
                ent.verification_status     = new_status
                ent.architecture_confidence = dscore.architecture_confidence
                ent.syntax_confidence       = dscore.syntax_confidence
                ent.verification_level      = dscore.verification_level
                ent.updated_at              = now_iso
                if new_tier is not None:
                    ent.skill_tier = new_tier

                results.append({
                    "entity_id":           ent.entity_id,
                    "name":                ent.name,
                    "confidence_score":    dscore.final_score,
                    "architecture":        dscore.architecture_confidence,
                    "syntax":              dscore.syntax_confidence,
                    "verification_level":  dscore.verification_level,
                    "evidence_multiplier": dscore.evidence_multiplier,
                    "evidence_count":      dscore.evidence_count,
                })

            db.commit()

        logger.info(
            "[profile/force-recalculate] user=%s  recalculated=%d",
            user_id, len(results),
        )
        return {
            "recalculated": len(results),
            "entities":     results,
        }

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[profile/force-recalculate] Failed for user=%s", user_id)
        raise HTTPException(
            status_code=500,
            detail="Recalculation failed. Please try again shortly.",
        ) from exc


# ── Conversational Onboarding ─────────────────────────────────────────────────

class InterviewMessageRequest(BaseModel):
    session_id: str
    message:    str


class StartInterviewRequest(BaseModel):
    """
    Optional context hints from the frontend (e.g. from a future auth session).
    If omitted, the backend reads authoritative data from USER_PROFILE directly.
    """
    user_name:    Optional[str] = None   # e.g. "Jamie Smith" or just "Jamie"
    current_role: Optional[str] = None   # e.g. "Team Lead – Partnerships & Support at Acme Co"
    intent:       Optional[str] = None   # e.g. "optimize_gaps" for the gap-drill flow


@router.post("/interview/start")
async def start_interview(
    req:  StartInterviewRequest = StartInterviewRequest(),
    user: CurrentUser = Depends(get_current_user),
):
    """
    Create a new profile interview session for the authenticated user.

    The opening message is generated dynamically — Adam addresses the user by
    name and skips redundant onboarding questions by loading the user's existing
    CV/profile data from the backend.

    Accepts an optional JSON body with user_name and current_role hints.
    The backend's own USER_PROFILE always takes precedence over these hints.

    Returns the session_id and the agent's personalized opening message.
    """
    from backend.agents.profile_interviewer import start_session
    try:
        state = await start_session(
            user_id               = user.user_id,
            user_name_override    = req.user_name,
            current_role_override = req.current_role,
            user_email            = user.email or None,
            intent                = req.intent,
        )
        return state
    except Exception as exc:
        logger.exception("[profile/interview/start] Failed")
        raise AppError("ai_failed", status_code=500, detail="Failed to start interview session. Please try again shortly.", feature="interview") from exc


@router.post("/interview/message", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def send_interview_message(
    req:  InterviewMessageRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """
    Send a user message to an active interview session.

    The session must belong to the authenticated user — returns 403 otherwise.
    """
    from backend.agents.profile_interviewer import process_message
    try:
        state = await process_message(req.session_id, req.message, user_id=user.user_id)
        return state
    except ValueError as exc:
        raise AppError("session_not_found", status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        logger.exception("[profile/interview/message] Failed")
        raise AppError("ai_failed", status_code=500, detail="Failed to process message. Please try again shortly.", feature="interview") from exc


@router.get("/interview/{session_id}")
async def get_interview_session(
    session_id: str,
    user:       CurrentUser = Depends(get_current_user),
):
    """Fetch the current state of an interview session owned by the caller."""
    from backend.agents.profile_interviewer import get_session
    try:
        return get_session(session_id, user_id=user.user_id)
    except ValueError as exc:
        raise AppError("session_not_found", status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@router.post("/interview/{session_id}/resume", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def resume_interview_session(
    session_id: str,
    user:       CurrentUser = Depends(get_current_user),
):
    """
    Resume an existing profile interview session owned by the caller.

    Generates a context-aware "Resume & Status" message.
    Returns 404 if the session does not exist, 403 if it belongs to another user.
    """
    from backend.agents.profile_interviewer import resume_session
    try:
        state = await resume_session(session_id, user_id=user.user_id)
        return state
    except ValueError as exc:
        raise AppError("session_not_found", status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        logger.exception("[profile/interview/resume] Failed")
        raise AppError("ai_failed", status_code=500, detail="Failed to resume interview session. Please try again shortly.", feature="interview") from exc


@router.post("/interview/{session_id}/upload", dependencies=[Depends(llm_rate_limit), Depends(daily_ai_spend_limit)])
async def upload_verification_document(
    session_id: str,
    claim:      str        = Form(..., max_length=500, description="The exact claim being verified"),
    doc_type:   str        = Form("document", max_length=50, description="transcript | diploma | employment_letter | military_record | certificate"),
    file:       UploadFile = File(...),
    user:       CurrentUser = Depends(get_current_user),
):
    """
    Upload a document (PDF or image) to verify a specific profile claim.

    The document is parsed and cross-referenced with the stated claim.
    If verified, the confidence_map entry for that claim is updated to 100%.

    The session must belong to the authenticated user — returns 403 otherwise.
    Returns the verification result and updated confidence_map.
    """
    from backend.agents.profile_interviewer import get_session
    from backend.services.document_verifier import verify_document
    from backend.repositories import profile_interview_repository

    # Validate session (also enforces ownership)
    try:
        session_state = get_session(session_id, user_id=user.user_id)
    except ValueError as exc:
        raise AppError("session_not_found", status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    # Read file
    content = await file.read()
    if len(content) > 10 * 1024 * 1024:  # 10 MB cap
        raise AppError("file_too_large", status_code=413, detail="File too large (max 10 MB).", max_mb=10)

    fname = file.filename or "upload"
    ext   = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    if not _content_matches_extension(content, ext):
        raise AppError("file_mismatch",
            status_code=422,
            detail=f"File content does not match its .{ext} extension.",
        )

    # Verify
    try:
        result = await verify_document(
            file_content  = content,
            filename      = fname,
            claim         = claim,
            document_type = doc_type,
        )
    except Exception as exc:
        logger.exception("[profile/interview/upload] Verification failed")
        raise AppError("ai_failed",
            status_code=500,
            detail="Document verification failed. Please try again shortly.", feature="verification",
        ) from exc

    # Update confidence_map in DB if verified/partial
    new_confidence = result.get("confidence")
    if new_confidence is not None:
        # Re-fetch immediately before merging (not the pre-verification
        # session_state) so a concurrent write to this session during the
        # verify_document() LLM call is never clobbered.
        fresh = profile_interview_repository.get(session_id)
        if fresh:
            cmap = dict(fresh["confidence_map"] or {})
            # Find the matching claim by label
            claim_lower = claim.lower()
            for k, v in cmap.items():
                if claim_lower in (v.get("label") or "").lower():
                    cmap[k] = {
                        **v,
                        "score":    new_confidence,
                        "status":   result["status"],
                        "evidence": file.filename,
                    }
                    break
            doc_refs = list(fresh["document_refs"] or [])
            doc_refs.append({
                "filename":        file.filename,
                "claim":           claim,
                "status":          result["status"],
                "confidence":      new_confidence,
                "extracted_facts": result.get("extracted_facts", {}),
                "match_notes":     result.get("match_notes", ""),
            })
            profile_interview_repository.update_confidence_and_docs(
                session_id, confidence_map=cmap, document_refs=doc_refs,
            )

    return {
        "verification": result,
        "session_id":   session_id,
    }


# ── GET /api/profile/{user_id}/confidence-matrix ─────────────────────────────

@router.get("/{user_id}/confidence-matrix")
def get_confidence_matrix_endpoint(
    user_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """
    Returns the category Confidence Matrix for the RadarChart.

    Categories: Technical | Leadership | Data | Product | Business | Domain.
    Only the categories the user has entities in are returned (at least 3).

    Each category score is computed by:
      1. Grouping profile_entities by category (keyword match, then entity type)
      2. Re-weighting evidence by source credibility (cv_parse=0.4, portfolio=0.8,
         conversation_star=0.9, certification=0.7)
      3. Applying exponential recency decay (via confidence_math.freshness_factor)
      4. Geometric combination → 0-100 score per entity → mean per category

    Response shape (recharts RadarChart ready):
      {
        "user_id": "...",
        "radar_data": [
          { "category": "Technical",  "value": 78.4, "count": 21 },
          { "category": "Leadership", "value": 85.1, "count": 4 },
          { "category": "Data",       "value": 62.7, "count": 9 }
        ],
        "entity_breakdown": [
          { "entity_id": "...", "name": "Python", "category": "Technical", "score": 88.2 },
          ...
        ],
        "computed_at": "2026-06-08T..."
      }
    """
    if user.user_id != user_id:
        raise HTTPException(status_code=403, detail="You may only access your own confidence matrix.")

    try:
        # Single load of profile_entities + evidence for both outputs below —
        # get_confidence_matrix()/get_entity_breakdown() each used to load
        # this independently (2 extra DB round trips for the same data).
        entity_rows, evidence_by_entity = load_entities_and_evidence(ENGINE, user_id)
        radar_data = compute_radar(entity_rows, evidence_by_entity, user_id)
    except Exception as exc:
        logger.exception(
            "[confidence-matrix] radar scoring failed for user=%s: %s", user_id, exc
        )
        raise HTTPException(status_code=500, detail="Radar scoring failed. Please try again shortly.") from exc

    try:
        entity_breakdown = compute_breakdown(entity_rows, evidence_by_entity)
    except Exception as exc:
        logger.exception(
            "[confidence-matrix] entity breakdown failed for user=%s: %s", user_id, exc
        )
        # Non-fatal — return empty breakdown rather than a 500 so the chart still renders
        entity_breakdown = []

    return {
        "user_id":          user_id,
        "radar_data":       radar_data,
        "entity_breakdown": entity_breakdown,
        "computed_at":      datetime.now(timezone.utc).isoformat(),
    }


# ── POST /api/profile/{user_id}/manual-verify/start ──────────────────────────

class ManualVerifyStartRequest(BaseModel):
    entity_id: str

@router.post("/{user_id}/manual-verify/start")
async def start_manual_verification(
    user_id:  str,
    body:     ManualVerifyStartRequest,
    user:     CurrentUser = Depends(get_current_user),
):
    """
    Initiates a manual (syntax) verification session for a specific entity.

    The session is of type 'manual_assessment' — Ariel delivers a time-boxed
    whiteboard-style quiz (no AI autocomplete, no code execution helpers).
    On completion, a 'manual_assessment' evidence record is written, and
    the entity's syntax_confidence + verification_level are recomputed.

    Returns the new ArielSession id and a first-turn prompt to send to
    POST /api/ariel/probe/message.
    """
    if user.user_id != user_id:
        raise HTTPException(status_code=403, detail="Forbidden.")

    import uuid as _uuid

    entity = profile_entity_repository.get_for_user(body.entity_id, user_id)
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found.")

    # Guard: don't allow a manual_assessment session to re-promote an
    # already VERIFIED_MANUAL entity to a higher tier — they can only
    # re-verify to refresh freshness.
    if entity.verification_level == "VERIFIED_MANUAL":
        logger.info(
            "[manual-verify/start] entity=%s already VERIFIED_MANUAL — refreshing",
            body.entity_id,
        )

    session_id = str(_uuid.uuid4())
    return {
        "session_id":    session_id,
        "entity_id":     body.entity_id,
        "entity_name":   entity.name,
        "session_type":  "manual_assessment",
        "first_prompt":  (
            f"I'll now ask you to demonstrate your hands-on '{entity.name}' skills "
            f"in a short whiteboard-style session. No AI tools, no autocomplete. "
            f"Ready? Tell me: what is the core concept behind {entity.name}, and "
            f"write a minimal working example from memory."
        ),
        "instructions": (
            "Answer without AI assistance. Your response is scored for correctness "
            "and depth — not syntax perfection. When you submit, Ariel will evaluate "
            f"and write a 'manual_assessment' evidence record for '{entity.name}'."
        ),
    }
