"""
Company-level Eightfold adapter (Microsoft, Teva, Amdocs, PayPal, ...).

Eightfold career sites run on the company's own host and name the company by
a `domain` parameter (Teva's site is careers.teva, its domain tevapharm.com).
There are two public JSON APIs, and a tenant answers only one of them:

    PCSX  GET {host}/api/pcsx/search?domain={d}&query=&location=Israel&start=n
          → {data: {count, positions: [{id, name, locations, postedTs, workLocationOption, positionUrl}]}}
          GET {host}/api/pcsx/position_details?position_id={id}&domain={d}&hl=en
          → {data: {jobDescription, publicUrl, ...}}
    v2    GET {host}/api/apply/v2/jobs?domain={d}&location=Israel&start=n&num=10
          → {count, positions: [{id, name, locations, t_create, canonicalPositionUrl}]}
          GET {host}/api/apply/v2/jobs/{id}?domain={d}
          → {job_description, canonicalPositionUrl, ...}

On 2026-11-28 Microsoft and Amdocs answered PCSX (v2 gave 403 "Not authorized
for PCSX"), Teva answered v2. PCSX is tried first, v2 when it is refused.

Israel only: the list is filtered to Israel server-side, and each position's
own locations are checked again. Pages are 10 positions; the JD costs one
detail call each, up to MAX_POSTINGS per company per run.

company_url: the career site with its domain, e.g.
    https://apply.careers.microsoft.com/careers?domain=microsoft.com
    https://www.careers.teva/careers?domain=tevapharm.com
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

from backend.schemas.job import JobMatch
from backend.scrapers.ats_board_adapters import _age_label, in_israel
from backend.scrapers.base_scraper import BaseScraper, make_job_id, minimal_job_match
from backend.scrapers.parsing_engine import ParsingEngine
from backend.scrapers.workday_adapter import _DETAIL_CONCURRENCY, _USER_AGENT, _send

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_PAGE = 10
MAX_POSTINGS = 50


def parse_site(company_url: str) -> Optional[tuple[str, str]]:
    """(origin, domain) from an Eightfold career-site URL, or None."""
    parsed = urlparse(company_url.strip())
    host = (parsed.hostname or "").lower()
    domain = (parse_qs(parsed.query).get("domain") or [""])[0].strip().lower()
    if parsed.scheme != "https" or not host or not domain or "/" in domain:
        return None
    return f"https://{host}", domain


def _ts(value: object) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class EightfoldAdapter(BaseScraper):

    def __init__(self, company_name: str, company_url: str, user_id: str = "default") -> None:
        super().__init__(company_name, company_url)
        self._user_id = user_id
        self._site = parse_site(company_url)

    async def fetch_jobs(self) -> list[JobMatch]:
        """Fetch this company's Israeli positions. Never raises."""
        if not self._site:
            logger.warning("[EightfoldAdapter] %s — need https://{host}/...?domain={domain}, got %r",
                           self.company_name, self.company_url)
            return []
        origin, domain = self._site
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True, headers=headers) as client:
                api, positions = await self._list(client, origin, domain)
                positions = [p for p in positions if self._in_israel(p)][:MAX_POSTINGS]
                details = await self._details(client, origin, domain, api, positions)
        except Exception as exc:
            logger.warning("[EightfoldAdapter] %s — list fetch failed (%s): %s", self.company_name, origin, exc)
            return []

        jobs = [self._parse(origin, p, d) for p, d in zip(positions, details)]
        valid = [j for j in jobs if j is not None]
        logger.info("[EightfoldAdapter] %s — %s API, %d in Israel, %d details, %d valid",
                    self.company_name, api, len(positions), sum(1 for d in details if d), len(valid))
        return valid

    async def _page(self, client: httpx.AsyncClient, origin: str, domain: str, api: str, start: int):
        if api == "pcsx":
            resp = await _send(client, "GET", f"{origin}/api/pcsx/search",
                               params={"domain": domain, "query": "", "location": "Israel", "start": start})
        else:
            resp = await _send(client, "GET", f"{origin}/api/apply/v2/jobs",
                               params={"domain": domain, "location": "Israel", "start": start, "num": _PAGE})
        if resp.status_code in (401, 403, 404):
            return None
        resp.raise_for_status()
        data = resp.json()
        body = data.get("data") if api == "pcsx" and isinstance(data, dict) else data
        if not isinstance(body, dict) or not isinstance(body.get("positions"), list):
            raise ValueError(f"unexpected Eightfold {api} response: {type(body).__name__}")
        return int(body.get("count") or 0), [p for p in body["positions"] if isinstance(p, dict)]

    async def _list(self, client: httpx.AsyncClient, origin: str, domain: str) -> tuple[str, list[dict]]:
        for api in ("pcsx", "v2"):
            first = await self._page(client, origin, domain, api, 0)
            if first is None:
                continue
            total, positions = first
            start = len(positions)
            while positions and start < min(total, MAX_POSTINGS * 2):
                page = await self._page(client, origin, domain, api, start)
                if not page or not page[1]:
                    break
                positions += page[1]
                start += len(page[1])
            return api, positions
        raise ValueError("neither the PCSX nor the v2 API answered")

    @staticmethod
    def _locations(p: dict) -> list[str]:
        locs = p.get("locations") or []
        if isinstance(locs, str):
            locs = [locs]
        return [str(x) for x in (p.get("location"), *locs) if x]

    def _in_israel(self, p: dict) -> bool:
        return "IL" in (p.get("standardizedLocations") or []) or any(in_israel(x) for x in self._locations(p))

    async def _details(self, client: httpx.AsyncClient, origin: str, domain: str, api: str,
                       positions: list[dict]) -> list[Optional[dict]]:
        sem = asyncio.Semaphore(_DETAIL_CONCURRENCY)

        async def one(p: dict) -> Optional[dict]:
            async with sem:
                try:
                    if api == "pcsx":
                        resp = await _send(client, "GET", f"{origin}/api/pcsx/position_details",
                                           params={"position_id": p["id"], "domain": domain, "hl": "en"})
                        info = resp.json().get("data") if resp.status_code == 200 else None
                    else:
                        resp = await _send(client, "GET", f"{origin}/api/apply/v2/jobs/{p['id']}",
                                           params={"domain": domain})
                        info = resp.json() if resp.status_code == 200 else None
                    return info if isinstance(info, dict) else None
                except Exception as exc:
                    logger.debug("[EightfoldAdapter] detail failed for %s: %s", p.get("id"), exc)
            return None

        return list(await asyncio.gather(*(one(p) for p in positions)))

    def _parse(self, origin: str, p: dict, detail: Optional[dict]) -> Optional[JobMatch]:
        detail = detail or {}
        title = (p.get("name") or p.get("posting_name") or "").strip()
        apply_url = (detail.get("publicUrl") or detail.get("canonicalPositionUrl")
                     or p.get("canonicalPositionUrl") or "").strip()
        if not apply_url and p.get("positionUrl"):
            apply_url = f"{origin}{p['positionUrl']}"
        if not title or not apply_url:
            return None

        location = next((x for x in self._locations(p) if in_israel(x)), "Israel")
        if (p.get("workLocationOption") or p.get("work_location_option") or "").lower() == "remote":
            location = f"Remote · {location}"

        parts = [f"Position: {title}"]
        if p.get("department"):
            parts.append(f"Department: {p['department']}")
        body = ParsingEngine.html_to_text(detail.get("jobDescription") or detail.get("job_description") or "")
        if body:
            parts.append(body)
        has_body = bool(body)

        posted = _ts(p.get("postedTs") or p.get("t_create"))
        return minimal_job_match(
            job_id      = make_job_id(apply_url, prefix="eightfold"),
            title       = title,
            company     = self.company_name,
            location    = location,
            apply_url   = apply_url,
            jd_text     = "\n\n".join(parts) if has_body else None,   # metadata alone is not a JD
            posted_at   = _age_label(posted),
            source_type = self.source_type,
            user_id     = self._user_id,
        )
