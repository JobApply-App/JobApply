"""Company-level Ashby and HiBob adapters. Payload shapes trimmed from the live APIs on 2026-11-28."""
import httpx
import pytest

import backend.scrapers.ats_board_adapters as mod
from backend.scrapers.ats_board_adapters import AshbyBoardAdapter, HiBobBoardAdapter
from backend.scrapers.ats_detect import detect_from_html, detect_from_url
from backend.scrapers.scraper_manager import scraper_from_config

_ASHBY = {"jobs": [
    {"title": "Full Stack Developer", "jobUrl": "https://jobs.ashbyhq.com/moonactive/1",
     "location": "Tel Aviv ", "secondaryLocations": [], "workplaceType": "OnSite", "isRemote": False,
     "address": {"postalAddress": {"addressCountry": "Israel", "addressLocality": "Tel Aviv"}},
     "department": "R&D", "employmentType": "FullTime", "isListed": True,
     "descriptionPlain": "Build the game.", "publishedAt": "2026-11-20T10:00:00.000+00:00"},
    # Hybrid abroad with isRemote True: Ashby's isRemote is not "remote", workplaceType is.
    {"title": "Hybrid Bengaluru", "jobUrl": "https://jobs.ashbyhq.com/x/2", "location": "Bengaluru",
     "workplaceType": "Hybrid", "isRemote": True, "address": {"postalAddress": {"addressCountry": "India"}}},
    {"title": "Remote Sales", "jobUrl": "https://jobs.ashbyhq.com/x/3", "location": "USA",
     "workplaceType": "Remote", "isRemote": True, "descriptionHtml": "<p>Sell.</p>"},
    {"title": "London, with Israel second", "jobUrl": "https://jobs.ashbyhq.com/x/4", "location": "London",
     "workplaceType": "Hybrid", "secondaryLocations": [{"location": "Herzliya"}]},
    {"title": "Unlisted", "jobUrl": "https://jobs.ashbyhq.com/x/5", "location": "Tel Aviv", "isListed": False},
]}

_HIBOB = {"filterGroups": {}, "jobOpeningMetadata": [], "jobAdDetails": [
    {"id": "abc-1", "title": "Product Manager", "department": "Product", "employmentType": "Employee",
     "site": "Israel", "country": "Israel", "workspaceTypeId": "hybrid",
     "description": "<p>Own the roadmap.</p>", "requirements": "<ul><li>5 years</li></ul>",
     "publishedAt": "2026-11-12T18:10:50.630370Z",
     "postingLocations": [{"city": "Holon", "country": "Israel", "name": "Israel"}]},
    {"id": "abc-2", "title": "Lead PM", "site": "United States", "country": "United States",
     "workspaceTypeId": "remote", "description": "<p>Remote.</p>"},
    {"id": "abc-3", "title": "Azure Engineer", "site": "India", "country": "India", "workspaceTypeId": "hybrid",
     "postingLocations": [{"city": "Bengaluru", "country": "India"}]},
    {"id": "", "title": "No id", "country": "Israel"},
]}


def _mock(monkeypatch, payload):
    real = httpx.AsyncClient
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    return seen


async def test_ashby_keeps_israel_and_remote(monkeypatch):
    seen = _mock(monkeypatch, _ASHBY)
    jobs = await AshbyBoardAdapter("Moon Active", "https://jobs.ashbyhq.com/moonactive", user_id="u1").fetch_jobs()

    assert str(seen[0].url) == "https://api.ashbyhq.com/posting-api/job-board/moonactive"
    by_title = {j.title: j for j in jobs}
    assert set(by_title) == {"Full Stack Developer", "Remote Sales", "London, with Israel second"}
    fs = by_title["Full Stack Developer"]
    assert fs.location == "Tel Aviv" and fs.user_id == "u1" and fs.job_id.startswith("ashby-") and fs.posted_at
    assert "Department: R&D" in fs.jd_text and "Build the game." in fs.jd_text
    assert by_title["Remote Sales"].location == "Remote · USA"
    assert "Sell." in by_title["Remote Sales"].jd_text
    assert by_title["London, with Israel second"].location == "Herzliya"   # the Israeli office is shown


async def test_hibob_reads_job_ads_with_company_header(monkeypatch):
    seen = _mock(monkeypatch, _HIBOB)
    jobs = await HiBobBoardAdapter("Sapiens", "https://sapiens.careers.hibob.com/").fetch_jobs()

    assert str(seen[0].url) == "https://sapiens.careers.hibob.com/api/job-ad"
    assert seen[0].headers["companyidentifier"] == "sapiens"
    by_title = {j.title: j for j in jobs}
    assert set(by_title) == {"Product Manager", "Lead PM"}
    pm = by_title["Product Manager"]
    assert pm.apply_url == "https://sapiens.careers.hibob.com/jobs/abc-1"
    assert pm.location == "Israel" and pm.job_id.startswith("hibob-") and pm.posted_at
    assert "Own the roadmap." in pm.jd_text and "5 years" in pm.jd_text and "<p>" not in pm.jd_text
    assert by_title["Lead PM"].location == "Remote · United States"


@pytest.mark.parametrize("url,slug", [
    ("https://sapiens.careers.hibob.com", "sapiens"),
    ("https://sapiens.careers.hibob.com/jobs/abc", "sapiens"),
    ("sapiens", "sapiens"),
    ("https://careers.sapiens.com", None),
    ("https://front.hibob.com/careers", None),
])
def test_hibob_slug(url, slug):
    assert HiBobBoardAdapter("X", url)._slug == slug


@pytest.mark.parametrize("payload", [{"jobs": "nope"}, {"jobAdDetails": None}, []])
async def test_bad_payload_returns_empty(monkeypatch, payload):
    _mock(monkeypatch, payload)
    assert await AshbyBoardAdapter("X", "x").fetch_jobs() == []
    assert await HiBobBoardAdapter("X", "x").fetch_jobs() == []


def test_registry_builds_both():
    assert isinstance(scraper_from_config({"company_name": "L", "company_url": "lemonade", "adapter": "ashby"}),
                      AshbyBoardAdapter)
    assert isinstance(scraper_from_config({"company_name": "S", "company_url": "sapiens", "adapter": "hibob"}),
                      HiBobBoardAdapter)


@pytest.mark.parametrize("text,expected", [
    ('<a href="https://jobs.ashbyhq.com/moonactive/9f1eb9b4">', ("ashby", "https://jobs.ashbyhq.com/moonactive")),
    ('<a href="https://jobs.ashbyhq.com/27cfd344-670f-4dcd-8b13-0e18005b0d65">', None),   # Verint's dead link
    ('<link href="https://front.hibob.com/master/careers/styles.css">', None),            # HiBob's CDN, not a board
])
def test_detect_ashby(text, expected):
    assert detect_from_html(text) == expected


def test_detect_hibob_from_the_redirect_target():
    # careers.sapiens.com 301s to sapiens.careers.hibob.com; detect_ats checks resp.url.
    assert detect_from_url("https://sapiens.careers.hibob.com/") == ("hibob", "https://sapiens.careers.hibob.com")


def test_defaults_include_ashby_and_hibob_before_mobileye(monkeypatch):
    import backend.main as main_mod
    from backend.scrapers import scraper_manager as sm

    fresh = sm.ScraperManager()
    monkeypatch.setattr(sm, "SCRAPER_MANAGER", fresh)
    main_mod._seed_scraper_registry()

    names = [s.company_name for s in fresh._scrapers]
    for name in ("Lemonade", "Moon Active", "Finout", "HoneyBook", "Sapiens"):
        assert names.index(name) < names.index("Mobileye")
    assert all(s._slug for s in fresh._scrapers if isinstance(s, (AshbyBoardAdapter, HiBobBoardAdapter)))
