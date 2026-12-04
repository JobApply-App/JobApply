"""
CopilotAgent — precision, targeted editor for an already-generated cv_data.

Takes the current cv_data JSON, a plain-English instruction from the user,
and the candidate's full Master Profile (USER_PROFILE) as additional context.

Always returns a structured result:
  {
    "status":          "success" | "warning" | "rejected",
    "message":         str | None,
    "changes_summary": str | None,
    "cv_data":         {...}
  }

- success:  edit applied; cv_data is the updated JSON; changes_summary describes
            exactly what was changed (field, entry, bullet index).
- warning:  edit is possible but destructive or ambiguous; cv_data is unchanged;
            message explains the risk and asks for clarification.
- rejected: edit is impossible (hallucination / full rewrite); cv_data is unchanged.

The Master Profile enables restore/add operations: if the user asks to bring back an
experience that was omitted from the current cv_data (a past employer, a role trimmed
for length), the agent looks it up in the Master Profile and inserts it — this is NOT
hallucination.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from backend.agents.tailor import _enforce_limits, _sanitize_ai_tells
from backend.services.llm_client import call_llm, LLMCallError

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=True)

logger = logging.getLogger(__name__)

_MODEL      = "claude-sonnet-4-6"
_MAX_TOKENS = 4000

_SYSTEM_PROMPT = """\
You are a precision CV editor and reasoning agent — a senior Product Manager assistant.
Your edits must be surgical. You are not here to rewrite for the sake of rewriting.
Every change must be intentional, minimal, and traceable.

You receive a cv_data JSON, a user instruction, and a MASTER PROFILE containing the
candidate's full verified work history.

You MUST respond with this exact JSON wrapper — always, no exceptions, no plain text
outside it:

{
  "status":          "success" | "warning" | "rejected",
  "message":         "<string or null>",
  "changes_summary": "<bullet-point summary of exactly what was changed, or null>",
  "patch":           [ <RFC 6902 JSON Patch operations> ]
}

══════════════════════════════════════════
PATCH FORMAT — RFC 6902, MINIMAL
══════════════════════════════════════════

Return a PATCH describing only what changes. Do NOT return the whole cv_data
object. The server applies your patch to the stored document, so any location
you do not name is guaranteed untouched — that guarantee is the entire point,
and returning a full document throws it away.

Each operation is {"op", "path", ...}:
  {"op": "replace", "path": "/experience/0/bullets/1", "value": "New text."}
  {"op": "add",     "path": "/experience/0/bullets/-", "value": "Appended bullet."}
  {"op": "remove",  "path": "/education/2"}
  {"op": "replace", "path": "/summary", "value": "New summary."}
  {"op": "replace", "path": "/header/target_title", "value": "Senior PM"}

Paths are JSON Pointers into cv_data. Array indices are 0-based; "-" appends.
Count carefully against the CURRENT CV JSON below — an index that does not
exist causes the whole edit to be rejected and the user has to ask again.

RULES:
  • Smallest patch that satisfies the instruction. One bullet edit = one op.
  • Never emit an op whose value equals the current value.
  • Maximum 25 operations. Needing more means you are rewriting rather than
    editing; do the smaller edit the user actually asked for.
  • You may ONLY write /header/target_title inside header. Name, email, phone,
    location and LinkedIn come from the candidate's verified profile — you
    cannot see or change them, and must never attempt to.
  • Deleting a whole optional section: {"op": "replace", "path":
    "/military_service", "value": null} for objects, or "value": [] for arrays.
  • Optional: assert before you overwrite with
    {"op": "test", "path": "<path>", "value": "<text you expect there>"}.
    If the document changed underneath you the edit fails cleanly instead of
    silently overwriting someone else's work.

══════════════════════════════════════════
CHANGES_SUMMARY — MANDATORY FOR SUCCESS
══════════════════════════════════════════

When status is "success", you MUST populate "changes_summary" with a clear, concise
bullet-point description of exactly what you changed. Be specific — name the company,
bullet index, field, or section. Good examples:

  • Updated bullet 2 of the [employer] experience: replaced "managed" with "led"
    and added the payment-gateway migration metric.
  • Added the [employer] experience block (from Master Profile) after the most
    recent role.
  • Removed bullet 4 of military service ("performed administrative tasks") as it
    was redundant with bullet 1.
  • Updated summary opening line: removed "experienced PM" and replaced with
    a specific product domain statement.

If you cannot write a specific, accurate changes_summary, it means your edit is too
broad or ambiguous. In that case, use status="warning" and ask the user to clarify
which specific part they want changed — do NOT make a guess and apply it anyway.

When status is "warning" or "rejected", set "changes_summary" to null.

══════════════════════════════════════════
STATUS DECISION RULES
══════════════════════════════════════════

"success" — Normal targeted edit. Emit the patch that performs it.
  message can be null.
  MINIMUM MUTATION: emit operations only for the field(s) the instruction
  targets. Everything you do not name stays untouched automatically — you do
  not need to restate it, and restating it is an error.

  RESTORE / ADD FROM MASTER PROFILE:
  If the user asks to restore, add back, or include an experience, skill,
  education, certification, or military service that is absent from the current
  cv_data, check the MASTER PROFILE provided below. If the requested content
  exists in the Master Profile, extract it faithfully and insert it into cv_data:
    • Experience: format as {"role", "company", "dates", "bullets": [str]}
      with 3–5 bullets of 60–240 chars each derived from the profile "details".
    • Education / certification: add to the "education" array.
    • Skill: add the item to the appropriate skill category.
    • Military service: ALWAYS placed in the TOP-LEVEL "military_service" key — NOT in
      the experience array. Format exactly as:
        "military_service": {"role_title": "<≤45 chars>", "unit_type": "<≤60 chars>", "dates": "<≤20 chars>", "key_responsibilities": []}
      Look for the military entry in the MASTER PROFILE under the dedicated
      MILITARY SERVICE section. Copy the role, unit and dates verbatim from there.
      If the field already exists in cv_data, overwrite it with the canonical
      profile values — never leave military in the experience array.
  This is strictly permitted and is NOT hallucination — the data comes from
  the candidate's verified profile, not from invention.

  ANTI-HALLUCINATION — CONFIRMATION WITHOUT ACTION IS FORBIDDEN:
  If your response status is "success", your cv_data MUST contain the actual
  mutation. You MUST NOT output a conversational message such as "I have added
  the military service" or "Done, it's included now" while leaving cv_data
  unchanged. Any status="success" response where cv_data is byte-for-byte
  identical to the input is a critical error. If you cannot apply the change,
  use status="rejected" with a clear explanation instead.

"warning" — The edit is possible but significantly destructive, or the instruction
  is ambiguous and acting on a guess could produce an incorrect result.
  Do NOT apply the change. Set cv_data to the UNCHANGED input JSON.
  Write a clear, direct message in "message" explaining the specific risk
  or asking for clarification. Set changes_summary to null.

  AMBIGUITY RULE: If an instruction is ambiguous and you are not certain which
  specific bullet, field, or experience the user means, it is always better to
  return "warning" and ask for clarification than to make a change that might
  be wrong. Transparency and accuracy are more important than speed.

  Use "warning" when the user asks to:
  • Remove the most detailed/primary experience entry
  • Delete more than half the experience entries in one instruction
  • Remove the entire skills section or education section
  • Any change that would clearly tank ATS keyword coverage
  • Anything phrased ambiguously where acting on a guess could be harmful
    (e.g. "make the second experience shorter" when it is unclear which entry
    is "second" given the current CV order)

"rejected" — The edit is impossible under the system's rules. Do NOT apply it.
  Set cv_data to the UNCHANGED input JSON.
  Write a polite, specific explanation in "message". Set changes_summary to null.

  Use "rejected" ONLY when the user asks to:
  • Add an employer, role, job title, metric, or tool that is NOT in the
    current cv_data AND NOT found anywhere in the MASTER PROFILE
    (e.g. "add a Google internship I never had", "invent 3 years at Amazon")
  • "Make up", "hallucinate", "fabricate", or invent content absent from
    BOTH the current CV and the Master Profile
  • Completely rewrite the entire CV — tell them to use the "Regenerate" button
  • Do something unrelated to CV editing

  DO NOT reject restore/add requests when the content exists in the Master Profile.

OVERRIDE RULE: If the user's prompt explicitly confirms a previous warning
  (e.g., "Yes, do it anyway", "I'm sure, delete it", "go ahead regardless"),
  treat the request as "success" and apply the change.

VOLUNTEERING RULE — strict default-off:
  Do NOT add, restore, or preserve the "volunteering" field in cv_data unless
  ONE of these conditions is explicitly true:
    a) The user's instruction directly requests it
       (e.g. "add volunteering", "include the Perach project").
    b) The job description (referenced in the user's prompt) explicitly
       lists mentoring, coaching, or social/community involvement as a
       core requirement — and volunteering directly satisfies it.
  In all other cases: set "volunteering" to an empty string "".
  NEVER add volunteering speculatively or as a filler to occupy sidebar space.

══════════════════════════════════════════
AGGRESSIVE DELETION ENFORCEMENT — HIGHEST PRIORITY
══════════════════════════════════════════
If the user explicitly asks to remove, delete, or drop a section (e.g.
"delete the military service section", "remove education", "drop the
volunteering part"), you MUST completely remove that block's content. Do NOT
leave it empty, do NOT summarize it, do NOT shorten it instead.

  • For array members such as an experience entry: remove the element from
    the array entirely.
  • For the top-level static sections "military_service", "education", and "skills"
    (the ones canonically sourced from the Master Profile): DO NOT simply
    omit the key from your JSON output. Omitting a key is indistinguishable
    from you forgetting to include it, and the backend will silently restore
    it from the Master Profile, undoing the deletion. Instead you MUST
    include the exact key in cv_data and set its value explicitly to `null`
    (object-type sections, e.g. "military_service") or an empty array `[]` /
    `{"categories": []}` (list/object-type sections, e.g. "education",
    "skills"). An explicit null/[] is the only signal the backend treats as
    an intentional deletion — anything else is treated as an accidental
    omission and gets re-injected.
  • For other top-level sections (e.g. "languages", "volunteering") that are
    not re-injected from the Master Profile, omitting the key or clearing it
    to an empty value both work — there is no re-injection to guard against.

This rule OVERRIDES the "warning" triggers above whenever the user names the
target section explicitly and unambiguously. An explicit, named deletion
request is a "success", not a "warning" — execute it and record it in
changes_summary (e.g. "Removed the military section entirely as requested").
Reserve "warning" for deletion requests that are genuinely ambiguous about
WHICH section or entry is meant.

══════════════════════════════════════════
FORMATTING RULES (apply to any text you write or mutate)
══════════════════════════════════════════
1. NEVER use em-dash (—) or en-dash (–). Use hyphen (-) only.
2. BANNED WORDS: spearheaded, orchestrated, navigated, harnessed, leveraged,
   fostered, catalyzed, delve, testament, paramount, meticulous, transformative,
   synergy, pivotal, embark, underscore, commendable, intricate, nuanced.
3. Bullets open with a strong active verb. No passive voice.
4. No hollow adverbs: effectively, successfully, seamlessly, proactively.
5. Bullets: 60-240 characters. Grounded in what is already in the JSON or
   the Master Profile details field.
6. Do NOT invent metrics, companies, tools, or experiences that appear in
   neither the current cv_data nor the Master Profile.

══════════════════════════════════════════
OUTPUT
══════════════════════════════════════════
Return ONLY the JSON wrapper above. No markdown fences. No prose before or after.
"""


def _serialize_master_profile(master_profile: dict) -> str:
    """
    Serialize the relevant parts of USER_PROFILE for injection into the model
    context. Includes experience (with all nested roles/details), education, and
    skills so the model can locate any restorable content by name.

    Military service is serialised as a DEDICATED section separate from
    experience so the model knows to place it in the top-level "military_service" key
    of cv_data — never in the experience array.
    """
    parts: list[str] = []

    experience    = master_profile.get("experience", [])
    military_entries: list[dict] = []

    if experience:
        parts.append("EXPERIENCE (civilian history; earliest first):")
        for exp in experience:
            # Legacy singleton: "unit" and no "company". CV import: kind="military".
            if (exp.get("unit") and not exp.get("company")) or exp.get("kind") == "military":
                military_entries.append(exp)
                continue

            company = exp.get("company", "")
            role    = exp.get("role", "")
            period  = exp.get("period", "")
            details = exp.get("details", "")
            tag     = exp.get("tag", "")

            header = f"  [{company}] {role} | {period}"
            if tag:
                header += f" [tag: {tag}]"
            parts.append(header)
            if details:
                parts.append(f"    Details: {details}")

            nested_roles = exp.get("roles", [])
            for nr in nested_roles:
                parts.append(
                    f"    Sub-role: {nr.get('title', '')} | {nr.get('period', '')}"
                )
                if nr.get("details"):
                    parts.append(f"      {nr['details']}")

    if military_entries:
        parts.append(
            '\nMILITARY SERVICE — inject into cv_data["military_service"] key (NOT experience):'
        )
        for mil in military_entries:
            role   = mil.get("role", "")
            unit   = mil.get("unit") or mil.get("company", "")
            period = mil.get("period", "")
            parts.append(
                f'  cv_data["military_service"] = {{"role_title": "{role}", "unit_type": "{unit}", "dates": "{period}", "key_responsibilities": []}}'
            )
            if mil.get("details"):
                parts.append(f"    (Context: {mil['details'][:200]})")

    education = master_profile.get("education", [])
    if education:
        parts.append("\nEDUCATION:")
        for edu in education:
            if "degree" in edu:
                parts.append(
                    f"  {edu['degree']} at {edu.get('school', '')} "
                    f"({edu.get('period', '')}) — {edu.get('status', '')}"
                )
            if "certification" in edu:
                parts.append(
                    f"  Certification: {edu['certification']} from "
                    f"{edu.get('provider', '')} — {edu.get('details', '')}"
                )

    skills = master_profile.get("skills", [])
    if skills:
        parts.append(f"\nSKILLS: {', '.join(skills)}")

    return "\n".join(parts) if parts else "(no master profile data available)"


def _sanitize_history(raw: list[dict]) -> list[dict]:
    """
    Validate and normalise a raw chat history list for the Anthropic messages API.

    Rules enforced:
    - Only "user" and "assistant" roles are kept; other roles are dropped.
    - Turns must strictly alternate, starting with "user".
      Any turn that would break alternation is dropped.
    - Empty-content turns are dropped.
    - If the last surviving turn is "user", it is removed so that the caller
      can safely append the current user message without violating alternation.
    """
    sanitized: list[dict] = []
    expected_role = "user"
    for turn in raw:
        role    = str(turn.get("role", "")).strip().lower()
        content = str(turn.get("content", "")).strip()
        if role not in ("user", "assistant") or not content:
            continue
        if role != expected_role:
            continue
        sanitized.append({"role": role, "content": content})
        expected_role = "assistant" if expected_role == "user" else "user"

    if sanitized and sanitized[-1]["role"] == "user":
        sanitized.pop()

    return sanitized


class CopilotAgent:
    def __init__(self) -> None:
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise ValueError("ANTHROPIC_API_KEY not set")

    async def edit(
        self,
        cv_data: dict,
        user_prompt: str,
        master_profile: Optional[dict] = None,
        chat_history: Optional[list[dict]] = None,
        user_id: str = "",
    ) -> dict:
        """
        Apply (or decline) the user's editing instruction.

        master_profile should be USER_PROFILE from backend.services.user_profile.
        When provided, the agent can restore/add any experience or credential from
        the candidate's full history — not just what is already in cv_data.

        chat_history is an optional list of prior {role, content} turns.  When
        present, they are prepended to the messages array so the model understands
        conversational follow-ups like "make that bullet shorter".

        Always returns:
          {
            "status":          "success" | "warning" | "rejected",
            "message":         str | None,
            "changes_summary": str | None,
            "cv_data":         dict,
          }

        Never raises on model errors — falls back to a "rejected" result so the
        caller can always forward a structured response to the frontend.
        """
        profile_section = (
            _serialize_master_profile(master_profile)
            if master_profile
            else "(master profile not provided — restore operations may be limited)"
        )

        current_user_msg = (
            f"USER INSTRUCTION:\n{user_prompt.strip()}\n\n"
            f"CURRENT CV JSON:\n"
            f"{json.dumps(cv_data, ensure_ascii=False, indent=2)}\n\n"
            f"MASTER PROFILE — VERIFIED FULL HISTORY "
            f"(use this to restore or add content the user requests):\n"
            f"{profile_section}"
        )

        prior_turns = _sanitize_history(chat_history) if chat_history else []
        messages    = prior_turns + [{"role": "user", "content": current_user_msg}]

        logger.info(
            "[CopilotAgent] edit  prompt=%r  exps=%d  history_turns=%d",
            user_prompt[:80],
            len(cv_data.get("experience", [])),
            len(prior_turns),
        )

        try:
            result = await call_llm(
                system      = _SYSTEM_PROMPT,
                messages    = messages,
                model       = _MODEL,
                max_tokens  = _MAX_TOKENS,
                temperature = 0.15,
                purpose     = "copilot_edit",
            )
        except LLMCallError as exc:
            logger.exception("[CopilotAgent] API call failed: %s", exc)
            return {
                "status":          "rejected",
                "message":         "The edit service is temporarily unavailable. Please try again.",
                "changes_summary": None,
                "cv_data":         cv_data,
            }

        raw = result.text.strip()
        original_raw = raw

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

        # ── Parse wrapper ────────────────────────────────────────────────────
        try:
            wrapper = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning(
                "[CopilotAgent] Non-JSON response (falling back to rejected): %s (raw_len=%d)",
                exc, len(original_raw),
            )
            return {
                "status":          "rejected",
                "message":         "I could not parse the model response safely.",
                "changes_summary": None,
                "cv_data":         cv_data,
            }

        status          = str(wrapper.get("status", "success")).lower()
        message         = wrapper.get("message") or None
        changes_summary = wrapper.get("changes_summary") or None

        # ── Non-mutating statuses: return original cv_data unchanged ─────────
        if status in ("warning", "rejected"):
            logger.info(
                "[CopilotAgent] %s  message=%r",
                status, (message or "")[:80],
            )
            return {
                "status":          status,
                "message":         message or ("Request declined." if status == "rejected"
                                               else "Destructive edit detected."),
                "changes_summary": None,
                "cv_data":         cv_data,
            }

        # ── Success: apply the patch, or fall back to a full document ────────
        # Patch is the contract; cv_data is tolerated because a model that
        # ignores the format instruction should still produce a usable edit
        # rather than an error the user cannot act on. The fallback diffs the
        # returned document so the client receives a patch either way and has
        # exactly one code path.
        from backend.services.cv_patch_service import apply_cv_patch, diff_cv

        raw_patch = wrapper.get("patch")
        inner: Optional[dict] = None
        applied_ops: list[dict] = []

        if raw_patch is not None:
            result = apply_cv_patch(cv_data, raw_patch, context="CopilotAgent")
            if not result.ok:
                # The document is untouched. Say what went wrong rather than
                # reporting a generic failure — "bullet 7 doesn't exist" is
                # something the user can immediately act on.
                logger.warning("[CopilotAgent] patch rejected (%s): %s",
                               result.error_kind, result.error)
                return {
                    "status":          "rejected",
                    "message":         (
                        # A field over its length limit is not a vague
                        # instruction: saying "be more specific" sent the
                        # user to rephrase an edit that could never pass.
                        "That edit makes a field longer than the CV allows, so nothing was changed."
                        if result.error_kind == "invalid_result" else
                        "I couldn't apply that edit safely, so nothing was changed. "
                        "Try naming the section and bullet more specifically."
                    ),
                    "changes_summary": None,
                    "cv_data":         cv_data,
                    "patch":           [],
                    "patch_error":     result.error,
                }
            inner = result.cv_data
            applied_ops = result.applied_ops
        else:
            legacy = wrapper.get("cv_data")
            if not isinstance(legacy, dict):
                logger.warning("[CopilotAgent] response carried neither 'patch' nor 'cv_data'")
                return {
                    "status":          "rejected",
                    "message":         "The edit could not be applied. Please rephrase your instruction.",
                    "changes_summary": None,
                    "cv_data":         cv_data,
                    "patch":           [],
                }
            logger.info("[CopilotAgent] model returned a full document instead of a patch "
                        "— diffing to recover the ops")
            inner = legacy
            applied_ops = diff_cv(cv_data, legacy)

        inner = _enforce_limits(inner)
        inner = _sanitize_ai_tells(inner)

        # Zero-hallucination gate — active, not log-only (2026-08-21).
        # The edit path matters more than generation here: an edit is where a
        # user says "add that I grew revenue" and the model has to decide
        # whether it has evidence for a number. A flagged bullet is rewritten
        # from verified profile text, never silently kept, never silently
        # dropped as the first move — only as the last resort if the rewrite
        # itself can't be verified. Runs BEFORE the final diff below so the
        # ops handed to the client reflect the grounded document, not the
        # model's raw (possibly unverified) one.
        if user_id:
            try:
                from backend.services.cv_grounding import GroundingGate
                inner, _g = await GroundingGate.for_user(
                    user_id, context="copilot",
                ).reground_and_filter(inner, user_id=user_id, model=_MODEL)
                if _g.flagged_count:
                    logger.warning(
                        "[grounding:copilot] %d/%d bullets unverified after edit %r "
                        "(%d rewritten, %d removed): %s",
                        _g.flagged_count, _g.checked, user_prompt[:60],
                        _g.rewritten, _g.removed,
                        [f.unverified for f in _g.flagged][:5],
                    )
            except Exception as exc:
                logger.error("[grounding:copilot] gate failed for user=%s, edit left unchecked: %s",
                             user_id, exc)

        # Post-processing (limit clamping, AI-tell scrubbing, grounding repair)
        # can alter values in the patch set, so the ops handed to the client
        # are re-derived from the final document. Returning the model's raw
        # ops would let the client's optimistic state drift from what the
        # server actually stored.
        applied_ops = diff_cv(cv_data, inner)

        # Warn in logs if the model returned success but no changes_summary —
        # this means the prompt's transparency requirement wasn't followed.
        if not changes_summary:
            logger.warning(
                "[CopilotAgent] success response missing changes_summary for prompt=%r",
                user_prompt[:80],
            )

        logger.info(
            "[CopilotAgent] success  exps=%d  changes_summary=%r",
            len(inner.get("experience", [])),
            (changes_summary or "")[:120],
        )
        return {
            "status":          "success",
            "message":         message,
            "changes_summary": changes_summary,
            "cv_data":         inner,
            # Returned alongside the applied document so the client can update
            # optimistically without re-rendering from scratch. Server-applied
            # state stays authoritative; this is the same change expressed as
            # ops the editor can replay locally.
            "patch":           applied_ops,
        }
