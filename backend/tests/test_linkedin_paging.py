"""LinkedIn guest search paging: real page size, skipping jobs already saved, stopping at a target."""
import uuid

import pytest

import backend.scripts.linkedin_israel_jobs as li


def _page_html(ids):
    return "".join(
        f'<li><a class="base-card__full-link" href="https://il.linkedin.com/jobs/view/role-at-co-{i}?trk=x"></a>'
        f'<h3>Role {i}</h3><h4><a href="https://linkedin.com/company/co">Co</a></h4>'
        f'<span class="job-search-card__location">Tel Aviv</span></li>'
        for i in ids
    )


@pytest.fixture
def fake_linkedin(monkeypatch):
    """35 cards, served 10 per request at whatever `start` asks for, like the guest API."""
    cards = [str(4400000000 + n) for n in range(35)]
    starts = []

    def fetch_page(session, keywords, location, hours, start, **kw):
        starts.append(start)
        return _page_html(cards[start:start + 10])

    monkeypatch.setattr(li, "fetch_page", fetch_page)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    return cards, starts


def _run(**kw):
    return li.scrape_jobs_in_batches(keywords="", location="Israel", hours=168, max_pages=kw.pop("max_pages", 20),
                                     batch_size=2, delay_between_requests=0, delay_between_batches=0, **kw)


def test_pages_follow_the_cards_actually_returned(fake_linkedin):
    cards, starts = fake_linkedin
    jobs = _run()
    assert starts == [0, 10, 20, 30, 35]              # not 0, 25, 50: that skipped 15 of every 25
    assert len(jobs) == 35


def test_skips_saved_jobs_and_stops_at_target(fake_linkedin):
    cards, starts = fake_linkedin
    saved = set(cards[:12])                            # an earlier run saved the newest 12
    jobs = _run(target_new=15, known_ids=lambda ids: saved & set(ids))
    got = [li.extract_linkedin_job_id(j.job_url) for j in jobs]
    assert got == cards[12:27]                         # the next 15, none of the saved ones
    assert starts == [0, 10, 20]


def test_target_without_db_counts_every_card(fake_linkedin):
    jobs = _run(target_new=5)
    assert len(jobs) == 5


def test_max_pages_still_caps_requests(fake_linkedin):
    cards, starts = fake_linkedin
    _run(max_pages=2, target_new=100, known_ids=lambda ids: set())
    assert starts == [0, 10]


def test_existing_linkedin_job_ids_reads_the_table():
    from backend.repositories.linkedin_job_repository import bulk_upsert_jobs, existing_linkedin_job_ids
    from backend.services.linkedin_job_normalize import build_normalized_job, compute_data_hash

    job_id = str(uuid.uuid4().int)[:10]
    row = build_normalized_job({"title": "PM", "company": "Co", "location": "Tel Aviv",
                                "job_url": f"https://il.linkedin.com/jobs/view/pm-at-co-{job_id}"})
    row["data_hash"] = compute_data_hash(row)
    assert row["linkedin_job_id"] == job_id
    bulk_upsert_jobs([row])
    assert existing_linkedin_job_ids([job_id, "1"]) == {job_id}
    assert existing_linkedin_job_ids([]) == set()
