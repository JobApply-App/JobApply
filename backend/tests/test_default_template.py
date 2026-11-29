"""
Every new CV opened in Modern, with no way to choose: a user who preferred
another design re-picked it each time. The user can now set a default.
"""
from types import SimpleNamespace

import pytest

import backend.api.routes.resumes as resumes
from backend.core.errors import AppError


@pytest.fixture()
def answers(monkeypatch):
    store = {}
    monkeypatch.setattr(resumes.profile_repository, "get_answer", lambda uid, key: store.get(key))
    monkeypatch.setattr(resumes.profile_repository, "set_answer", lambda uid, key, v: store.__setitem__(key, v))
    return store


USER = SimpleNamespace(user_id="u1")


async def test_new_cvs_open_in_the_users_default(answers):
    assert resumes._default_template("u1") == "midnight"
    await resumes.set_default_template(resumes.DefaultTemplateRequest(template_id="sage"), user=USER)
    assert resumes._default_template("u1") == "sage"
    assert (await resumes.list_templates(user=USER))["default_template"] == "sage"


async def test_an_unknown_design_is_refused(answers):
    with pytest.raises(AppError):
        await resumes.set_default_template(resumes.DefaultTemplateRequest(template_id="nope"), user=USER)


def test_the_design_on_screen_wins_over_the_default(answers):
    answers["cv_default_template"] = "ats_clean"
    assert resumes._cv_template("u1", SimpleNamespace(template_id="espresso")) == "espresso"
    assert resumes._cv_template("u1", SimpleNamespace()) == "ats_clean"


def test_designs_saved_before_the_redesign_map_to_a_current_one(answers):
    """The five designs replaced on 2026-11-29 are still saved as defaults
    and may still be sent by an open tab; each maps to its closest new one."""
    answers["cv_default_template"] = "t5_techmodern"
    assert resumes._default_template("u1") == "sage"
    assert resumes._cv_template("u1", SimpleNamespace(template_id="t2_modern")) == "midnight"
    answers["cv_default_template"] = "gone"
    assert resumes._default_template("u1") == "midnight"
