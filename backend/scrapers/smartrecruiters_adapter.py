"""
Company-level SmartRecruiters adapter.

    list    GET https://api.smartrecruiters.com/v1/companies/{company}/postings?country=il&limit=100&offset=n
            → {totalFound, content: [{id, name, ref, releasedDate, location{city, country, remote}, ...}]}
    detail  GET {ref}  (= .../postings/{id})
            → {postingUrl, jobAd: {sections: {jobDescription, qualifications, ...: {text: html}}}, ...}

The list is filtered to Israel server-side (country=il), so this adapter is
Israel only, like Workday. The JD is only on the detail endpoint: one call per
posting, up to MAX_POSTINGS per company per run. A posting whose detail call
fails is still kept, with its list fields and no JD.

company_url:
    https://jobs.smartrecruiters.com/CheckPointSoftwareTechnologies2
    https://careers.smartrecruiters.com/CheckPointSoftwareTechnologies2
    CheckPointSoftwareTechnologies2
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

import httpx

from backend.schemas.job import JobMatch
from backend.scrapers.ats_board_adapters import _age_label, _iso, in_israel
from backend.scrapers.base_scraper import BaseScraper, make_job_id, minimal_job_match
from backend.scrapers.parsing_engine import ParsingEngine
from backend.scrapers.workday_adapter import _DETAIL_CONCURRENCY, _USER_AGENT, _send

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_PAGE = 100
MAX_POSTINGS = 50
_HOSTS = ("jobs.smartrecruiters.com", "careers.smartrecruiters.com")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_API = "https://api.smartrecruiters.com/v1/companies/{0}/postings"


def parse_company(company_url: str) -> Optional[str]:
    raw = company_url.strip()
    if "://" not in raw:
        return raw if _ID_RE.match(raw) else None
    parsed = urlparse(raw)
    if (parsed.hostname or "").lower() not in _HOSTS:
        return None
    first = parsed.path.strip("/").split("/")[0]
    return first if first and _ID_RE.match(first) else None


class SmartRecruitersAdapter(BaseScraper):

    def __init__(self, company_name: str, company_url: str, user_id: str = "default") -> None:
        super().__init__(company_name, company_url)
        self._user_id = user_id
        self._company = parse_company(company_url)

    async def fetch_jobs(self) -> list[JobMatch]:
        """Fetch this company's Israeli postings. Never raises."""
        if not self._company:
            logger.warning("[SmartRecruitersAdapter] %s — not a SmartRecruiters URL: %r",
                           self.company_name, self.company_url)
            return []
        url = _API.format(self._company)
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True, headers=headers) as client:
                postings: list[dict] = []
                offset, total = 0, None
                while len(postings) < MAX_POSTINGS and (total is None or offset < total):
                    resp = await _send(client, "GET", url,
                                       params={"country": "il", "limit": _PAGE, "offset": offset})
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                        raise ValueError(f"unexpected SmartRecruiters response: {type(data).__name__}")
                    total = int(data.get("totalFound") or 0)
                    if not data["content"]:
                        break
                    postings += [p for p in data["content"] if isinstance(p, dict)]
                    offset += _PAGE
                postings = postings[:MAX_POSTINGS]
                details = await self._details(client, postings)
        except Exception as exc:
            logger.warning("[SmartRecruitersAdapter] %s — list fetch failed (%s): %s", self.company_name, url, exc)
            return []

        jobs = [self._parse(p, d) for p, d in zip(postings, details)]
        valid = [j for j in jobs if j is not None]
        logger.info("[SmartRecruitersAdapter] %s — %d listed in Israel, %d details, %d valid",
                    self.company_name, len(postings), sum(1 for d in details if d), len(valid))
        return valid

    async def _details(self, client: httpx.AsyncClient, postings: list[dict]) -> list[Optional[dict]]:
        sem = asyncio.Semaphore(_DETAIL_CONCURRENCY)

        async def one(p: dict) -> Optional[dict]:
            ref = p.get("ref") or ""
            if not ref.startswith(_API.format(self._company)):     # only ever call the API we listed from
                return None
            async with sem:
                try:
                    resp = await _send(client, "GET", ref)
                    if resp.status_code == 200 and isinstance(resp.json(), dict):
                        return resp.json()
                except Exception as exc:
                    logger.debug("[SmartRecruitersAdapter] detail failed for %s: %s", ref, exc)
            return None

        return list(await asyncio.gather(*(one(p) for p in postings)))

    def _parse(self, p: dict, detail: Optional[dict]) -> Optional[JobMatch]:
        title = (p.get("name") or "").strip()
        if not title or not p.get("id"):
            return None
        loc = p.get("location") or {}
        city = (loc.get("city") or "").strip()
        location = ", ".join(x for x in (city, "Israel") if x)
        if (loc.get("country") or "").lower() != "il" and not in_israel(loc.get("fullLocation") or ""):
            return None
        if loc.get("remote"):
            location = f"Remote · {location}"

        detail = detail or {}
        apply_url = (detail.get("postingUrl")
                     or f"https://jobs.smartrecruiters.com/{self._company}/{p['id']}").strip()

        parts = [f"Position: {title}"]
        dept = (p.get("department") or {}).get("label") or (p.get("function") or {}).get("label")
        if dept:
            parts.append(f"Department: {dept}")
        if (p.get("typeOfEmployment") or {}).get("label"):
            parts.append(f"Employment: {p['typeOfEmployment']['label']}")
        sections = ((detail.get("jobAd") or {}).get("sections") or {})
        has_body = False
        for key in ("jobDescription", "qualifications", "additionalInformation"):
            body = ParsingEngine.html_to_text((sections.get(key) or {}).get("text") or "")
            if body:
                parts.append(body)
                has_body = True

        posted: Optional[datetime] = _iso(p.get("releasedDate"))
        return minimal_job_match(
            job_id      = make_job_id(apply_url, prefix="smartrecruiters"),
            title       = title,
            company     = self.company_name,
            location    = location or "Israel",
            apply_url   = apply_url,
            jd_text     = "\n\n".join(parts) if has_body else None,   # metadata alone is not a JD
            posted_at   = _age_label(posted),
            source_type = self.source_type,
            user_id     = self._user_id,
        )
