"""The CV writer gets each role's own lines, not a 1-2 sentence summary of them.

Until 2026-11-29 CV extraction stored every role as a 1-2 sentence summary and
kept nothing else, so the writer had about one sentence per role to build 3-4
bullets from (docs/research/11-cv-writer-gap-analysis.md).
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from backend.services import cv_aggregator_service as agg
from backend.services import user_profile
from backend.services.user_profile import _merged_experience

LINES = [
    "Manage 45 mid-market accounts worth 2.1 million dollars in annual recurring revenue",
    "Net revenue retention of 108% in 2023 through renewals and seat expansion",
    "Run quarterly business reviews with customers' sales directors",
]


def _cv(**role) -> dict:
    base = {"company": "Tallow CRM", "role": "Customer Success Manager",
            "start": "2022", "end": "present", "kind": "job",
            "summary": "Manages mid-market accounts."}
    return {"experiences": [{**base, **role}]}


def test_the_extraction_prompt_asks_for_verbatim_lines():
    assert '"bullets"' in agg._AGGREGATION_SYSTEM
    assert "verbatim" in agg._AGGREGATION_SYSTEM
    assert "never summarise" in " ".join(agg._AGGREGATION_SYSTEM.split())


def test_a_hebrew_cv_line_is_stored_as_one_english_line():
    # Profile facts are stored in English (migration c5a91b3e7d02); a Hebrew CV
    # is translated line by line, not summarised.
    assert "one faithful English line" in agg._AGGREGATION_SYSTEM


def test_bullet_symbols_go_and_the_text_stays():
    raw = ["• " + LINES[0], "- " + LINES[1], "1. " + LINES[2], "  ", None]
    assert agg._clean_bullets(raw) == LINES


def test_a_line_that_starts_with_a_number_keeps_it():
    assert agg._clean_bullets(["40 tickets a day by chat", "2.1M ARR book"]) == [
        "40 tickets a day by chat", "2.1M ARR book",
    ]


def test_missing_or_odd_bullets_become_an_empty_list():
    assert agg._clean_bullets(None) == []
    assert agg._clean_bullets({"a": 1}) == []
    assert agg._clean_bullets("• one\n• two") == ["one", "two"]


async def test_extraction_keeps_the_lines_it_was_given(monkeypatch):
    claims = {"personal": {}, "skills": [], "education": [], "summary": "",
              "experiences": [
                  {**_cv()["experiences"][0], "bullets": ["• " + l for l in LINES]},
                  {**_cv(company="Meridale Software")["experiences"][0]},  # no bullets key
              ]}

    async def fake_llm(**kwargs):
        return SimpleNamespace(text=json.dumps(claims))

    monkeypatch.setattr(agg, "call_llm", fake_llm)
    out = await agg.aggregate_cv_claims(["some cv text"], user_id="u1")
    assert out["experiences"][0]["bullets"] == LINES
    assert out["experiences"][1]["bullets"] == []


def test_the_profile_uses_the_cv_lines():
    exp = _merged_experience({"experience": [], "cv_data": _cv(bullets=LINES)})
    assert exp[0]["bullets"] == LINES


def test_an_older_upload_falls_back_to_its_summary():
    exp = _merged_experience({"experience": [], "cv_data": _cv()})
    assert exp[0]["bullets"] == ["Manages mid-market accounts."]


def test_the_writer_text_keeps_the_lines_apart(monkeypatch):
    monkeypatch.setattr(user_profile, "_onboarding_row_profile",
                        lambda uid: {"experience": [], "cv_data": _cv(bullets=LINES)})
    monkeypatch.setattr(user_profile, "_metrics_doc_personal", lambda uid: {})
    monkeypatch.setattr(user_profile, "_auth_metadata_personal", lambda uid: {})
    monkeypatch.setattr(user_profile, "_master_profile_verified_email", lambda uid: "")
    details = user_profile.get_profile("u1")["experience"][0]["details"]
    assert details == " • ".join(LINES)
