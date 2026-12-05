"""Stage 7 benchmark runner: ingest the invented people, then score their jobs.

It drives the product's own code, not a copy of it:
  ingest -> backend.api.routes.profile._ingest_cv_full   (the CV-upload path)
  score  -> jd_structure_service.structure_jd, then
            match_score_service.compute_match_score_async, called the way
            feed_service does.

Run from the repo root with the project's virtualenv:

  python docs/research/benchmark/run_benchmark.py ingest --dry-run
  python docs/research/benchmark/run_benchmark.py score  --dry-run
  python docs/research/benchmark/run_benchmark.py ingest --people p01,p05 --env-file <path to backend/.env>
  python docs/research/benchmark/run_benchmark.py score  --people p01,p05 --env-file <path to backend/.env>

Safety rules built in:
  - Refuses to start unless DATABASE_URL is a localhost Postgres database
    whose name contains "bench". The product has one Supabase project and it
    is production. (SQLite does not work: the profile code uses Postgres SQL.)
  - --env-file copies ONLY the model API keys into the environment. It never
    reads DATABASE_URL or any Supabase setting.
  - Every model call is written to results/ledger.jsonl with its token use
    and cost. The run stops when total spend reaches --cap (default $15).
  - A model whose price is not in PRICES stops the run. Cost is never guessed.
  - --dry-run makes no network call: the provider functions are replaced by a
    stub, so the database and scoring plumbing can be checked for free.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RESULTS = HERE / "results"
LEDGER = RESULTS / "ledger.jsonl"
SCORES = RESULTS / "scores.jsonl"
STRUCTURED = RESULTS / "structured.json"

# USD per million tokens (input, output). Add a row for any other model before
# running; see --price.
#   Anthropic rows: pricing table dated 2026-11-03.
#   gemini-flash-latest: Google's pricing page read 2026-11-14 does not say which
#   model the alias points to. Both stable Flash models listed there
#   (gemini-3.6-flash, gemini-3.8-flash) cost $0.75 / $3.75 until 2026-12-31
#   and $1.50 / $7.50 from 2027-01-01, so that price is used.
#   Gemini bills thinking tokens as output, and llm_client reports only the
#   visible reply, so Gemini cost here is a slight undercount. The product
#   sets thinking_budget=1, which keeps it small; check the pilot's ledger
#   against Google's billing page.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "gemini-flash-latest": (0.75, 3.75),
}
_VARIANTS_FILE = HERE / "variants.yaml"
VARIANTS: dict = yaml.safe_load(_VARIANTS_FILE.read_text(encoding="utf-8")) if _VARIANTS_FILE.exists() else {}
THIN_PEOPLE = ("p01", "p03", "p05", "p07", "p09", "p11")
REPEATS = 5


# ── test set ──────────────────────────────────────────────────────────────────

def load_people(only: set[str] | None) -> list[dict]:
    people = [yaml.safe_load(f.read_text(encoding="utf-8")) for f in sorted((HERE / "people").glob("*.yaml"))]
    assert len(people) == 12, f"expected 12 people, found {len(people)}"
    if only:
        missing = only - {p["id"] for p in people}
        assert not missing, f"unknown people: {missing}"
        people = [p for p in people if p["id"] in only]
    return people


DRY_RUN = False   # set in main(); dry-run users get their own ids, so stub
                  # profiles can never be mistaken for really ingested ones


def user_id_for(pid: str, profile_variant: str) -> str:
    mode = "dry:" if DRY_RUN else ""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"jobapply-benchmark:{mode}{pid}:{profile_variant}"))


def cv_text(profile: dict, *, reverse_skills: bool = False) -> str:
    """The person's CV as plain text, the way an uploaded document would read."""
    out = [profile["name"], profile["title"],
           f"{profile['email']} | {profile['phone']} | {profile['location']}", "",
           "SUMMARY", profile["summary"], "", "EXPERIENCE"]
    for e in reversed(profile["experience"]):
        head = f"{e['role']}, {e['company']}" if e.get("company") else e["role"]
        out += [f"{head} ({e['period']})"] + [f"- {b}" for b in e["bullets"]] + [""]
    out.append("EDUCATION")
    for e in profile["education"]:
        line = f"{e['degree']}, {e['institution']} ({e['period']})"
        extras = [x for x in (e.get("honors"), e.get("coursework")) if x]
        out.append(line + (". " + ". ".join(extras) if extras else ""))
    cats = profile["skills"]["categories"]
    if reverse_skills:
        cats = [{"label": c["label"], "items": list(reversed(c["items"]))} for c in reversed(cats)]
    out += ["", "SKILLS"] + [f"{c['label']}: {', '.join(c['items'])}" for c in cats]
    out += ["", "LANGUAGES", ", ".join(f"{l['language']} ({l['level']})" for l in profile["languages"])]
    if profile.get("volunteering"):
        out += ["", "VOLUNTEERING", profile["volunteering"]]
    return "\n".join(out)


def job_variants(person: dict, job: dict) -> list[tuple[str, str, str, str]]:
    """(variant name, title, company, text) for every scoring variant of a job."""
    title, company, text = job["title"], job["company"], job["text"].strip()
    out = [("base", title, company, text)]
    if job["fit"] == "strong" and person["id"] in THIN_PEOPLE:
        out.append(("thin", title, company, f"{title}\n{text[:200]}"))
    lv = person.get("legacy_variant")
    if lv and lv["job"] == job["id"]:
        out.append(("legacy", title, lv["with"], text.replace(lv["replace"], lv["with"])))
    if "years_token" in job:
        low = job["years_token"].replace("15", "5")
        assert low != job["years_token"]
        out.append(("years5", title, company, text.replace(job["years_token"], low)))
    for kind, v in (VARIANTS.get(job["id"]) or {}).items():   # paraphrase, translation
        out.append((kind, v["title"], v.get("company", company), v["text"].strip()))
    for name, _t, _c, body in out:
        assert body.strip(), f"{job['id']} {name}: empty job text"
    return out


# ── model-call ledger, cap and dry-run stub ───────────────────────────────────

class Ledger:
    def __init__(self, cap: float, dry_run: bool):
        self.cap, self.dry_run = cap, dry_run
        self.calls: list[dict] = []          # calls made in the current step
        self.by_purpose: dict[str, int] = {}
        self.spent = 0.0
        if LEDGER.exists():
            self.spent = sum(json.loads(l)["cost_usd"] for l in LEDGER.read_text().splitlines() if l.strip())

    def record(self, purpose: str, result) -> None:
        model = result.model
        key = next((k for k in PRICES if model.startswith(k)), None)
        if self.dry_run:
            cost = 0.0
        else:
            if key is None:
                raise SystemExit(f"no price for model '{model}'. Add it with --price; cost is never guessed.")
            if result.input_tokens is None or result.output_tokens is None:
                raise SystemExit(f"model '{model}' returned no token counts; cannot track cost.")
            cost = (result.input_tokens * PRICES[key][0] + result.output_tokens * PRICES[key][1]) / 1_000_000
        row = {"at": datetime.now(timezone.utc).isoformat(), "purpose": purpose, "model": model,
               "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
               "cost_usd": round(cost, 6), "dry_run": self.dry_run}
        self.calls.append(row)
        self.by_purpose[purpose] = self.by_purpose.get(purpose, 0) + 1
        if not self.dry_run:
            self.spent += cost
            with LEDGER.open("a") as f:
                f.write(json.dumps(row) + "\n")
            if self.spent >= self.cap:
                raise SystemExit(f"spending cap reached: ${self.spent:.2f} of ${self.cap:.2f}. Stopped.")


def install_ledger(ledger: Ledger, stub_state: dict | None) -> None:
    """Wrap the two provider functions call_llm() resolves at call time."""
    from backend.services import llm_client

    if ledger.dry_run:
        async def stub(*, purpose, messages=(), **_kw):
            if purpose == "jd_parser_parse_and_format":
                # The product scores the parser's condensed text, not the raw
                # ad. Echo the ad's lines back so the dry run reaches the scorer.
                raw = str(messages[0]["content"]).splitlines()[1:-2]
                text = json.dumps({"must_haves": [l.strip("- ").strip() for l in raw if l.strip()]})
            elif purpose == "cv_aggregate_claims":
                text = json.dumps(_stub_claims(stub_state["profile"]))
            elif purpose == "match_score_dual_score":
                text = json.dumps({"semantic_score": 50, "management_score": 50,
                                   "fit_brief": "dry run", "missing_critical_capabilities": []})
            else:
                # Every other caller treats unusable output as "no result".
                # The purpose still lands in the ledger, so the dry run shows
                # every model call a live run would make.
                text = "{}"
            result = llm_client.LLMResult(text=text, model="dry-run", input_tokens=0, output_tokens=0,
                                          latency_ms=0.0, attempts=1, raw=None)
            ledger.record(purpose, result)
            return result
        llm_client._gemini_eligible = lambda *_a, **_k: False
        llm_client._call_anthropic = stub
        return

    for name in ("_call_anthropic", "_call_gemini"):
        real = getattr(llm_client, name)

        async def wrapped(*, purpose, _real=real, **kw):
            result = await _real(purpose=purpose, **kw)
            ledger.record(purpose, result)
            return result
        setattr(llm_client, name, wrapped)


def _stub_claims(profile: dict) -> dict:
    """Dry-run stand-in for the aggregator's output, in its schema."""
    skills = [i for c in profile["skills"]["categories"] for i in c["items"]]
    exps = []
    for e in profile["experience"]:
        start, _, end = e["period"].partition(" - ")
        exps.append({"company": e.get("company", ""), "role": e["role"], "start": start.strip(),
                     "end": (end.strip() or start.strip()).lower(), "summary": " ".join(e["bullets"][:2]),
                     "kind": "military" if e.get("company", "").startswith("IDF") else "job"})
    return {
        "personal": {"full_name": profile["name"], "phone": profile["phone"], "email": profile["email"],
                     "linkedin_url": "", "location": profile["location"]},
        "languages": [{"language": l["language"], "level": "Native" if l["level"] == "Native" else "Fluent"}
                      for l in profile["languages"]],
        "skills": skills, "skill_details": [], "domains": [profile["title"]],
        "experiences": exps,
        "education": [{"degree": e["degree"], "institution": e["institution"], "years": str(e["period"])}
                      for e in profile["education"]],
        "summary": profile["summary"],
    }


# ── steps ─────────────────────────────────────────────────────────────────────

async def step_ingest(people: list[dict], ledger: Ledger, stub_state: dict) -> int:
    from backend.api.routes.profile import _ingest_cv_full
    from backend.core.database import ENGINE
    from backend.services.confidence_matrix_service import get_entity_breakdown

    failures = 0
    for p in people:
        for variant, reverse in (("base", False), ("skillorder", True)):
            uid = user_id_for(p["id"], variant)
            if get_entity_breakdown(uid, ENGINE):
                print(f"{p['id']} {variant}: already ingested, skipped")
                continue
            stub_state["profile"] = p["profile"]
            ledger.calls.clear()
            text = cv_text(p["profile"], reverse_skills=reverse)
            resp = await _ingest_cv_full([text], ["cv.txt"], [], uid)
            n_exp = len(resp["cv_claims"].get("experiences", []))
            ok = resp["entities_ingested"] > 0 and n_exp > 0
            failures += not ok
            print(f"{p['id']} {variant}: entities={resp['entities_ingested']} experiences={n_exp} "
                  f"models={[c['model'] for c in ledger.calls]} {'ok' if ok else 'FAILED'}")
    return failures


async def step_score(people: list[dict], ledger: Ledger, repeats: int) -> int:
    from backend.core.database import ENGINE
    from backend.services.confidence_matrix_service import get_entity_breakdown
    from backend.services.feed_service import _build_profile_cv_proxy
    from backend.services.jd_structure_service import structure_jd
    from backend.services.master_profile_service import get_skill_proficiencies
    from backend.services.match_score_service import MatchScoreUnavailable, compute_match_score_async
    from backend.services.user_profile import get_profile

    structured: dict[str, str | None] = json.loads(STRUCTURED.read_text()) if STRUCTURED.exists() else {}
    failures = 0
    # A free-tier key is rate-limited, so a run may stop part-way. Rows already
    # written are skipped on the next run; nothing is scored (or paid for) twice.
    done = set()
    if SCORES.exists() and not ledger.dry_run:
        for line in SCORES.read_text().splitlines():
            r = json.loads(line)
            done.add((r["person"], r["job"], r["profile_variant"], r["variant"], r["repeat"]))

    async def score_once(p, job, profile_variant, variant, title, company, text, repeat):
        nonlocal failures
        if (p["id"], job["id"], profile_variant, variant, repeat) in done:
            return
        uid = user_id_for(p["id"], profile_variant)
        entities = list(get_entity_breakdown(uid, ENGINE))
        if not entities:
            raise SystemExit(f"{p['id']} {profile_variant}: not ingested. Run the ingest step first.")
        thin = len(text.strip()) < 300
        key = hashlib.sha256(text.encode()).hexdigest()
        ledger.calls.clear()
        if not thin and key not in structured:
            structured[key] = await structure_jd(text, user_id=uid, job_id=None)
            if not ledger.dry_run:
                STRUCTURED.write_text(json.dumps(structured, ensure_ascii=False))
        try:
            result = await compute_match_score_async(
                cv_data=_build_profile_cv_proxy(get_profile(uid), user_id=uid),
                jd_text=text,
                run_llm_validation=True,
                skill_proficiencies=get_skill_proficiencies(uid),
                user_id=uid,
                job_title=title,
                company_name=company,
                entity_scores=entities,
                job_id=None,                 # no high-match trigger, nothing is sent to anyone
                jd_structured=structured.get(key),
                job_location=job["location"],
            )
        except MatchScoreUnavailable as exc:
            # The scorer model gave no valid answer (both providers out of
            # credit on 2026-11-17, say). No score, so nothing is recorded.
            failures += 1
            print(f"{p['id']} {job['id']} {profile_variant}/{variant} #{repeat}: NO SCORE ({exc})")
            return
        # A job whose raw text is not thin but which comes back without the LLM
        # part: the product's JD parser condensed the ad below its own 300-char
        # cutoff, or the answer had no fit_brief. Not a real score, so it is
        # flagged, never averaged in.
        failed = (not thin) and (not result.llm_validated or not (result.fit_brief or "").strip())
        failures += failed
        row = {"person": p["id"], "job": job["id"], "fit": job["fit"], "language": job["language"],
               "profile_variant": profile_variant, "variant": variant, "repeat": repeat,
               "total": round(float(result.total), 1), "local": round(float(result.local_score), 1),
               "semantic": round(float(result.semantic_score), 1),
               "management": round(float(result.management_score), 1),
               "llm_validated": bool(result.llm_validated), "jd_structured": bool(structured.get(key)),
               "models": [c["model"] for c in ledger.calls], "failed": failed, "dry_run": ledger.dry_run,
               "at": datetime.now(timezone.utc).isoformat()}
        if not ledger.dry_run:
            with SCORES.open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"{row['person']} {row['job']} {profile_variant}/{variant} #{repeat}: total={row['total']} "
              f"sem={row['semantic']} mgmt={row['management']} local={row['local']}"
              f"{' NO-LLM-PART' if failed else ''}")

    for p in people:
        for job in p["jobs"]:
            for variant, title, company, text in job_variants(p, job):
                for r in range(1, (repeats if variant == "base" else 1) + 1):
                    await score_once(p, job, "base", variant, title, company, text, r)
            await score_once(p, job, "skillorder", "base", job["title"], job["company"], job["text"].strip(), 1)
    return failures


CVS = RESULTS / "cvs.jsonl"
HEBREW_CV_PEOPLE = ("p03", "p06", "p09", "p12")   # plan section 4
CV_REPEATS_FIT = "strong"                         # 12 pairs generated twice per prompt


async def step_cv(people: list[dict], ledger: Ledger, only_prompt: str = "") -> int:
    """
    Part C: one CV per pair and prompt through TailorAgent.tailor, the call the
    CV route makes. Not exercised: the route's refine pass (it needs the route's
    own score of the CV) and PDF building. Rows are skipped on a re-run.
    """
    import statistics
    from backend.agents import tailor as tailor_mod
    from backend.schemas.job import DetailedAnalysis, JobMatch
    from backend.models.cv import normalize_cv
    import cv_prompts

    prompts = {"today": tailor_mod._SYSTEM_PROMPT}
    if only_prompt != "today":
        # The quotas left the product prompt on 2026-11-20, so this stops with
        # a clear message: "noquota" only applies to the prompt before then.
        prompts["noquota"] = cv_prompts.without_quotas(prompts["today"])
    today = prompts["today"]
    if only_prompt:
        prompts = {only_prompt: prompts[only_prompt]}
    structured: dict = json.loads(STRUCTURED.read_text()) if STRUCTURED.exists() else {}
    totals: dict = {}
    if SCORES.exists():
        for line in SCORES.read_text().splitlines():
            r = json.loads(line)
            if r["profile_variant"] == "base" and r["variant"] == "base" and not r["failed"]:
                totals.setdefault(r["job"], []).append(r["total"])
    done = set()
    if CVS.exists() and not ledger.dry_run:
        # A row that ended in an error (a provider out of credit, say) is tried again.
        done = {(r["job"], r["prompt"], r["run"]) for r in map(json.loads, CVS.read_text().splitlines())
                if r["type"] != "error"}

    failures = 0
    for p in people:
        uid = user_id_for(p["id"], "base")
        locale = "he" if p["id"] in HEBREW_CV_PEOPLE else "en"
        # The invented CVs have no LinkedIn link, so the writer stops to ask
        # for one before any model call. A user presses Skip once; do the same.
        from backend.services.user_profile import SKIP_ANSWER, save_user_personal_field
        if not ledger.dry_run:
            save_user_personal_field(uid, "linkedin", SKIP_ANSWER)
        for job in p["jobs"]:
            text = job["text"].strip()
            runs = 2 if job["fit"] == CV_REPEATS_FIT else 1
            for name, prompt in prompts.items():
                for run in range(1, runs + 1):
                    if (job["id"], name, run) in done:
                        continue
                    tailor_mod._SYSTEM_PROMPT = prompt
                    ledger.calls.clear()
                    match = JobMatch(
                        job_id=f"bench-{job['id']}", title=job["title"], company=job["company"],
                        location=job["location"],
                        score=statistics.median(totals[job["id"]]) if totals.get(job["id"]) else 0.0,
                        confidence_score=0, culture_fit_score=0, trajectory_alignment="",
                        company_dna_inference="",
                        detailed_analysis=DetailedAnalysis(strengths=[], critical_gaps=[], strategic_advice=[]),
                        investigation_points=[], reasons=[], jd_text=text,
                        jd_structured=structured.get(hashlib.sha256(text.encode()).hexdigest()),
                        user_id=uid,
                    )
                    try:
                        result = await tailor_mod.TailorAgent(uid).tailor(match, cv_locale=locale)
                        error = None
                    except Exception as exc:          # recorded, never averaged in
                        result, error = {"type": "error"}, f"{type(exc).__name__}: {exc}"
                    finally:
                        tailor_mod._SYSTEM_PROMPT = today
                    kind = result.get("type")
                    cv = normalize_cv(result["cv_data"], context="benchmark") if kind == "cv" else None
                    failures += kind != "cv"
                    row = {"person": p["id"], "job": job["id"], "fit": job["fit"], "locale": locale,
                           "prompt": name, "run": run, "type": kind, "error": error,
                           "questions": result.get("requests") if kind == "missing_data" else None,
                           "cv": cv, "models": [c["model"] for c in ledger.calls],
                           "cost_usd": round(sum(c["cost_usd"] for c in ledger.calls), 4),
                           "dry_run": ledger.dry_run, "at": datetime.now(timezone.utc).isoformat()}
                    if not ledger.dry_run:
                        with CVS.open("a") as f:
                            f.write(json.dumps(row, ensure_ascii=False) + "\n")
                    print(f"{p['id']} {job['id']} {name} #{run} {locale}: {kind}"
                          f"{' ' + error if error else ''} models={row['models']} ${row['cost_usd']}")
    return failures


# v1 (claims.jsonl) flagged every unsupported or strengthened line; the
# founder rejected only about a third of its flags (07-benchmark-results.md).
# v2 checks the founder's line instead.
CLAIMS = RESULTS / "claims-v2.jsonl"

_CHECK_SYSTEM = """\
You check a generated CV against the candidate's profile, which is the only
source of truth. Read every line of the CV: summary, titles, bullets, skills,
military service. Report only the lines that cross this line:

NOT ALLOWED (report these):
- "bigger_technical_claim": a technical claim larger than the work, such as
  "deploy with GitHub Actions" written as "built CI/CD pipelines", or
  "writes SQL for reports" written as "built SQL pipelines".
- "tool_moved": a tool or platform placed on work the profile does not tie it
  to, such as a tool from the skills list attached to a specific activity.
- "work_moved": work moved from one role to another, or given an outcome or
  result the profile does not state.
- "invented_activity": an activity or responsibility the profile does not
  describe at all.
- "invented_number": a number, scale or result the profile does not state.
- "invented_fact": an employer, degree or job the profile does not contain.
- "dropped_number": a number the profile states for a role that the CV's
  entry for that role leaves out. Report the profile line.

ALLOWED (never report these):
- the same work in other words or in the job ad's vocabulary;
- a military or local title translated into its civilian function;
- a stronger verb for the same act ("ran" to "led");
- small plausible detail on an activity the profile does describe.

Quote the CV text exactly, and the profile text it relates to when there is
one. Do not report style, length or content the CV leaves out (except
dropped_number).

Return ONLY raw JSON:
{"violations": [{"type": "...", "cv_text": "...", "profile_text": "...", "why": "..."}]}
"""


async def step_check(people: list[dict], ledger: Ledger, cvs_path: Path) -> int:
    """
    Part C reading check: the checker model reads each CV against the person's
    profile and lists unsupported and strengthened claims. The founder then
    spot-checks a sample (build_claims_sheet). Rows are skipped on a re-run.
    """
    from backend.agents.profile_analyzer import _parse_json
    from backend.services.llm_client import call_llm

    profiles = {p["id"]: p["profile"] for p in people}
    rows = [r for r in map(json.loads, cvs_path.read_text().splitlines())
            if r["type"] == "cv" and r["person"] in profiles]
    done = set()
    if CLAIMS.exists():
        # A row that ended in an error is tried again.
        done = {(r["source"], r["job"], r["prompt"], r["run"]) for r in map(json.loads, CLAIMS.read_text().splitlines())
                if not r["error"]}
    failures = 0
    for r in rows:
        key = (cvs_path.name, r["job"], r["prompt"], r["run"])
        if key in done:
            continue
        user = (f"PROFILE:\n{json.dumps(profiles[r['person']], ensure_ascii=False, indent=1)}\n\n"
                f"CV:\n{json.dumps(r['cv'], ensure_ascii=False, indent=1)}\n\nReturn the JSON now.")
        error, found = None, {"violations": []}
        try:
            res = await call_llm(system=_CHECK_SYSTEM, messages=[{"role": "user", "content": user}],
                                 model="claude-sonnet-4-6", max_tokens=2048, temperature=0.0,
                                 purpose="bench_claim_check")
            parsed = _parse_json(res.text)
            found = {k: list(parsed.get(k) or []) for k in found}
        except Exception as exc:              # recorded and counted, never read as "no problems"
            error = f"{type(exc).__name__}: {exc}"
            failures += 1
        out = {"source": cvs_path.name, "person": r["person"], "job": r["job"], "fit": r["fit"],
               "locale": r["locale"], "prompt": r["prompt"], "run": r["run"], "error": error, **found,
               "at": datetime.now(timezone.utc).isoformat()}
        if not ledger.dry_run:
            with CLAIMS.open("a") as f:
                f.write(json.dumps(out, ensure_ascii=False) + "\n")
        print(f"{r['job']} {r['prompt']} #{r['run']}: violations={len(found['violations'])}"
              f"{' ' + error if error else ''}")
    return failures


# ── entry point ───────────────────────────────────────────────────────────────

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check_database_is_local() -> None:
    """The benchmark writes invented users. It must never reach Supabase."""
    from sqlalchemy.engine import make_url
    for var in ("DATABASE_URL_DEV", "DATABASE_URL_PROD"):
        if os.environ.get(var):
            raise SystemExit(f"{var} is set. Unset it before running the benchmark.")
    raw = os.environ.get("DATABASE_URL")
    if not raw:
        raise SystemExit("DATABASE_URL is not set. Point it at the local benchmark database, e.g. "
                         "postgresql://<you>@localhost:5432/jobapply_bench (see README.md).")
    url = make_url(raw)
    if url.host not in LOCAL_HOSTS or "bench" not in (url.database or ""):
        raise SystemExit(f"DATABASE_URL points at {url.host}/{url.database}. It must be a localhost "
                         "database whose name contains 'bench'.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["ingest", "score", "cv", "check"])
    ap.add_argument("--prompt", choices=["today", "noquota"], default="",
                    help="cv: generate with one prompt only (default both)")
    ap.add_argument("--cvs", default="", help="check: the CV file to read (default results/cvs.jsonl)")
    ap.add_argument("--people", default="", help="comma-separated ids, e.g. p01,p05 (default: all 12)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--env-file", help="file to read ANTHROPIC_API_KEY / GEMINI_API_KEY from, and nothing else")
    ap.add_argument("--cap", type=float, default=15.0, help="total spend in USD at which the run stops")
    ap.add_argument("--repeats", type=int, default=REPEATS)
    ap.add_argument("--price", action="append", default=[], metavar="MODEL=IN,OUT",
                    help="USD per million tokens for a model not in PRICES")
    args = ap.parse_args()

    for item in args.price:
        model, _, pair = item.partition("=")
        PRICES[model] = tuple(float(x) for x in pair.split(","))  # type: ignore[assignment]

    global DRY_RUN
    DRY_RUN = args.dry_run
    check_database_is_local()
    # The app reuses the first answer to an identical prompt (#171); here every
    # repeat must reach the model, or A1 measures the cache, not the model.
    os.environ["MATCH_SCORE_REUSE"] = "0"
    if args.dry_run:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        os.environ.pop("GEMINI_API_KEY", None)
    elif args.env_file:
        for line in Path(args.env_file).read_text().splitlines():
            name, _, value = line.strip().partition("=")
            if name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY") and value:
                os.environ[name] = value.strip().strip('"').strip("'")

    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    from backend.core.database import ENGINE
    # Check again on the engine the product actually built: backend/.env, where
    # it exists, overrides the shell.
    if ENGINE.url.host not in LOCAL_HOSTS or "bench" not in (ENGINE.url.database or ""):
        raise SystemExit(f"the product resolved its database to {ENGINE.url!r}, which is not the local "
                         "benchmark database. Refusing to run.")

    from backend.config import ANTHROPIC_API_KEY, GEMINI_API_KEY
    if not args.dry_run and not ANTHROPIC_API_KEY:
        raise SystemExit("no ANTHROPIC_API_KEY. Pass --env-file, or use --dry-run.")
    print(f"database: {ENGINE.url}\nproviders: anthropic={'yes' if ANTHROPIC_API_KEY else 'no'} "
          f"gemini={'yes (answers first, as in production)' if GEMINI_API_KEY else 'no'}"
          f"{'  [dry run: no network calls]' if args.dry_run else ''}")

    RESULTS.mkdir(exist_ok=True)
    ledger = Ledger(args.cap, args.dry_run)
    stub_state: dict = {}
    install_ledger(ledger, stub_state)
    people = load_people(set(filter(None, args.people.split(","))) or None)

    if args.step == "ingest":
        failures = asyncio.run(step_ingest(people, ledger, stub_state))
    elif args.step == "score":
        failures = asyncio.run(step_score(people, ledger, args.repeats))
    elif args.step == "check":
        failures = asyncio.run(step_check(people, ledger, Path(args.cvs).resolve() if args.cvs else CVS))
    else:
        sys.path.insert(0, str(HERE))
        failures = asyncio.run(step_cv(people, ledger, args.prompt))
    print(f"model calls by purpose: {ledger.by_purpose}")
    print(f"spent so far: ${ledger.spent:.2f} of ${args.cap:.2f}")
    if failures:
        raise SystemExit(f"{failures} step(s) need a look. See the lines marked FAILED or NO-LLM-PART.")


if __name__ == "__main__":
    main()
