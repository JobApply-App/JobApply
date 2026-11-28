"""SmartRecruiters and Eightfold adapters. Payload shapes trimmed from the live APIs on 2026-11-28."""
import json

import httpx
import pytest

import backend.scrapers.eightfold_adapter as ef_mod
import backend.scrapers.smartrecruiters_adapter as sr_mod
import backend.scrapers.workday_adapter as wd_mod
from backend.scrapers.ats_detect import detect_eightfold, detect_from_html
from backend.scrapers.eightfold_adapter import EightfoldAdapter, parse_site
from backend.scrapers.scraper_manager import scraper_from_config
from backend.scrapers.smartrecruiters_adapter import SmartRecruitersAdapter, parse_company

SR_API = "https://api.smartrecruiters.com/v1/companies/CheckPoint2/postings"


def _sr_posting(pid, name, city="Tel Aviv-Yafo", country="il", remote=False, ref=None):
    return {"id": pid, "name": name, "ref": ref or f"{SR_API}/{pid}", "releasedDate": "2026-11-25T13:00:06.185Z",
            "location": {"city": city, "country": country, "remote": remote, "fullLocation": f"{city}, , {'Israel' if country == 'il' else 'United States'}"},
            "typeOfEmployment": {"label": "Full-time"}, "function": {"label": "Finance"}}


SR_LIST = [_sr_posting("1", "Treasury Analyst"), _sr_posting("2", "Remote CSM", remote=True),
           _sr_posting("3", "Mislabelled", city="Austin", country="us"),
           _sr_posting("4", "Foreign ref", ref="https://evil.example/postings/4"),
           _sr_posting("5", "")]


def _mock(monkeypatch, module, handler):
    real = httpx.AsyncClient
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw))
    return seen


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr(wd_mod.asyncio, "sleep", instant)


def _sr_handler(request):
    if request.url.path.endswith("/postings"):
        assert request.url.params["country"] == "il"
        offset = int(request.url.params["offset"])
        return httpx.Response(200, json={"totalFound": len(SR_LIST), "content": SR_LIST[offset:offset + 100]})
    pid = request.url.path.rsplit("/", 1)[-1]
    if pid == "2":
        return httpx.Response(500)                       # detail fails: posting kept without a JD
    return httpx.Response(200, json={
        "postingUrl": f"https://jobs.smartrecruiters.com/CheckPoint2/{pid}-x",
        "jobAd": {"sections": {"jobDescription": {"text": "<p>Manage cash.</p>"},
                               "qualifications": {"text": "<ul><li>CPA</li></ul>"}}}})


async def test_smartrecruiters_israel_only_with_details(monkeypatch):
    seen = _mock(monkeypatch, sr_mod, _sr_handler)
    jobs = await SmartRecruitersAdapter("Check Point", "https://jobs.smartrecruiters.com/CheckPoint2").fetch_jobs()

    by_title = {j.title: j for j in jobs}
    assert set(by_title) == {"Treasury Analyst", "Remote CSM", "Foreign ref"}
    t = by_title["Treasury Analyst"]
    assert t.apply_url == "https://jobs.smartrecruiters.com/CheckPoint2/1-x"
    assert t.location == "Tel Aviv-Yafo, Israel" and t.job_id.startswith("smartrecruiters-") and t.posted_at
    assert "Manage cash." in t.jd_text and "CPA" in t.jd_text and "<p>" not in t.jd_text
    remote = by_title["Remote CSM"]
    assert remote.location == "Remote · Tel Aviv-Yafo, Israel"
    assert remote.apply_url == "https://jobs.smartrecruiters.com/CheckPoint2/2" and remote.jd_text is None
    assert not any("evil.example" in str(r.url) for r in seen)    # a ref off the API is never fetched


@pytest.mark.parametrize("url,company", [
    ("https://jobs.smartrecruiters.com/CheckPointSoftwareTechnologies2", "CheckPointSoftwareTechnologies2"),
    ("https://careers.smartrecruiters.com/CheckPoint2/jobs", "CheckPoint2"),
    ("CheckPoint2", "CheckPoint2"),
    ("https://example.com/CheckPoint2", None),
])
def test_smartrecruiters_parse_company(url, company):
    assert parse_company(url) == company


# ── Eightfold ────────────────────────────────────────────────────────────────

PCSX_POS = [
    {"id": 11, "name": "Principal Security Research", "locations": ["Israel, Multiple Locations"],
     "standardizedLocations": ["IL"], "postedTs": 1795103740, "department": "Security",
     "workLocationOption": "onsite", "positionUrl": "/careers/job/11"},
    {"id": 12, "name": "Remote PM", "locations": ["Herzliya, Israel"], "workLocationOption": "remote",
     "positionUrl": "/careers/job/12"},
    {"id": 13, "name": "Redmond role", "locations": ["Redmond, WA, US"], "standardizedLocations": ["US"],
     "positionUrl": "/careers/job/13"},
]


def _pcsx_handler(request):
    path, q = request.url.path, request.url.params
    assert q["domain"] == "microsoft.com"
    if path == "/api/pcsx/search":
        start = int(q["start"])
        return httpx.Response(200, json={"data": {"count": 3, "positions": PCSX_POS[start:start + 2]}})
    if path == "/api/pcsx/position_details":
        pid = q["position_id"]
        return httpx.Response(200, json={"data": {"jobDescription": f"<p>Job {pid}.</p>",
                                                  "publicUrl": f"https://apply.careers.microsoft.com/careers/job/{pid}"}})
    return httpx.Response(404)


async def test_eightfold_pcsx(monkeypatch):
    seen = _mock(monkeypatch, ef_mod, _pcsx_handler)
    jobs = await EightfoldAdapter("Microsoft", "https://apply.careers.microsoft.com/careers?domain=microsoft.com").fetch_jobs()

    assert all(r.url.host == "apply.careers.microsoft.com" for r in seen)
    assert all(r.url.params.get("location") in (None, "Israel") for r in seen)
    by_title = {j.title: j for j in jobs}
    assert set(by_title) == {"Principal Security Research", "Remote PM"}
    p = by_title["Principal Security Research"]
    assert p.apply_url == "https://apply.careers.microsoft.com/careers/job/11"
    assert "Job 11." in p.jd_text and "Department: Security" in p.jd_text and p.posted_at
    assert p.job_id.startswith("eightfold-")
    assert by_title["Remote PM"].location == "Remote · Herzliya, Israel"


def _v2_handler(request):
    path = request.url.path
    if path.startswith("/api/pcsx/"):
        return httpx.Response(403, json={"message": "Not authorized for PCSX"})
    if path == "/api/apply/v2/jobs":
        return httpx.Response(200, json={"count": 1, "positions": [
            {"id": 21, "name": "IT Project Manager", "location": "Shoham, Israel", "locations": ["Shoham, Israel"],
             "t_create": 1794321019, "canonicalPositionUrl": "https://www.careers.teva/careers/job/21"}]})
    if path == "/api/apply/v2/jobs/21":
        return httpx.Response(200, json={"job_description": "<p>Lead IT projects.</p>"})
    return httpx.Response(404)


async def test_eightfold_falls_back_to_v2(monkeypatch):
    _mock(monkeypatch, ef_mod, _v2_handler)
    jobs = await EightfoldAdapter("Teva", "https://www.careers.teva/careers?domain=tevapharm.com").fetch_jobs()
    assert [(j.title, j.location, j.apply_url) for j in jobs] == [
        ("IT Project Manager", "Shoham, Israel", "https://www.careers.teva/careers/job/21")]
    assert "Lead IT projects." in jobs[0].jd_text


async def test_eightfold_gives_up_when_both_apis_refuse(monkeypatch, caplog):
    _mock(monkeypatch, ef_mod, lambda r: httpx.Response(403))
    assert await EightfoldAdapter("X", "https://x.example/careers?domain=x.com").fetch_jobs() == []
    assert "neither the PCSX nor the v2 API answered" in caplog.text


@pytest.mark.parametrize("url,site", [
    ("https://www.careers.teva/careers?domain=tevapharm.com", ("https://www.careers.teva", "tevapharm.com")),
    ("https://jobs.amdocs.com/careers/job/1?domain=Amdocs.com&hl=en", ("https://jobs.amdocs.com", "amdocs.com")),
    ("https://jobs.amdocs.com/careers", None),                  # no domain
    ("http://jobs.amdocs.com/careers?domain=amdocs.com", None),  # not https
])
def test_eightfold_parse_site(url, site):
    assert parse_site(url) == site


# ── Detection and registry ──────────────────────────────────────────────────

def test_detect_smartrecruiters_link():
    html = '<a href="https://jobs.smartrecruiters.com/CheckPointSoftwareTechnologies2/744000151892659-area">'
    assert detect_from_html(html) == ("smartrecruiters", "https://jobs.smartrecruiters.com/CheckPointSoftwareTechnologies2")


@pytest.mark.parametrize("html,expected", [
    ('<link href="/eightfold-font-base.css"><div data-nosnippet>{&#34;domain&#34;: &#34;tevapharm.com&#34;, &#34;user&#34;: &#34;&#34;}</div>',
     ("eightfold", "https://www.careers.teva/careers?domain=tevapharm.com")),
    ('<script>{"domain": "tevapharm.com"}</script>', None),           # no Eightfold on the page
    ('<link href="/eightfold-font-base.css">', None),                  # Eightfold but no domain
])
def test_detect_eightfold(html, expected):
    assert detect_eightfold(html, "https://www.careers.teva/careers") == expected


def test_registry_and_defaults(monkeypatch):
    assert isinstance(scraper_from_config({"company_name": "C", "company_url": "CheckPoint2",
                                           "adapter": "smartrecruiters"}), SmartRecruitersAdapter)
    assert isinstance(scraper_from_config({"company_name": "T", "adapter": "eightfold",
                                           "company_url": "https://www.careers.teva/careers?domain=tevapharm.com"}),
                      EightfoldAdapter)

    import backend.main as main_mod
    from backend.scrapers import scraper_manager as sm
    fresh = sm.ScraperManager()
    monkeypatch.setattr(sm, "SCRAPER_MANAGER", fresh)
    main_mod._seed_scraper_registry()
    names = [s.company_name for s in fresh._scrapers]
    for name in ("Check Point", "Teva", "Microsoft", "Amdocs", "PayPal"):
        assert name in names
    assert all(s._site for s in fresh._scrapers if isinstance(s, EightfoldAdapter))
    assert all(s._company for s in fresh._scrapers if isinstance(s, SmartRecruitersAdapter))
