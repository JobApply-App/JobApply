"""
A whole CV is one non-streaming call. With Gemini refusing (402) every call
fell back to Anthropic, where Sonnet writes about 48 tokens a second, and the
client's default 60 s cut off any CV past ~2,900 tokens (2026-11-29).
"""
import inspect
import re

from backend.agents import tailor

SONNET_TOKENS_PER_S = 48  # production, 2026-11-26: 2,336 tokens in 49 s


def test_timeout_covers_a_cv_at_the_token_cap():
    assert tailor._LLM_TIMEOUT_S >= tailor._MAX_TOKENS / SONNET_TOKENS_PER_S


def test_timeout_fits_inside_the_clients_polling_deadline():
    # ApplierPreview.tsx polls for 420 s; every attempt must fit in it.
    assert tailor._LLM_TIMEOUT_S * (tailor._LLM_MAX_RETRIES + 1) <= 420


def test_both_cv_calls_pass_the_timeout():
    src = inspect.getsource(tailor)
    for purpose in ("tailor_cv", "tailor_refine"):
        call = re.search(r'purpose\s*=\s*"%s",(.*?)\)' % purpose, src, re.S)
        assert call, purpose
        assert "_LLM_TIMEOUT_S" in call.group(1) and "_LLM_MAX_RETRIES" in call.group(1), purpose
