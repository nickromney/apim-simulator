"""Token counting for the llm-* policies: cl100k_base by default, the length estimate on request."""

from __future__ import annotations

import gzip

import pytest

import app.llm_tokens as llm_tokens
from app.config import GatewayConfig
from app.llm_tokens import count_tokens
from app.policy_llm import _estimate_prompt_tokens
from app.policy_model import PolicyRuntime

PROMPT = "Tell me a short story about a small boat that sails across a wide blue sea."


def test_text_is_counted_as_the_live_service_counted_it() -> None:
    """The counts a live gateway's estimates implied on 2026-12-11."""
    assert count_tokens(PROMPT) == 17
    assert count_tokens("boat " * 300) == 301
    assert count_tokens("one two three four five") == 5


def test_special_token_spellings_count_as_text() -> None:
    assert count_tokens("<|endoftext|>") > 1


def test_the_estimate_is_about_four_characters_a_token() -> None:
    assert count_tokens(PROMPT, "estimate") == 19
    assert count_tokens("   ", "estimate") == 1
    assert count_tokens("", "estimate") == 0


@pytest.mark.parametrize(("tokenizer", "expected"), [("cl100k_base", 24), ("estimate", 26)])
def test_the_gateway_config_picks_the_tokeniser(tokenizer: str, expected: int) -> None:
    """3, plus 3 for the message and 1 for its role, plus the content's tokens."""
    runtime = PolicyRuntime(gateway_config=GatewayConfig(llm_tokenizer=tokenizer))
    body = b'{"messages": [{"role": "user", "content": "' + PROMPT.encode() + b'"}]}'
    assert _estimate_prompt_tokens(body, runtime) == expected


def test_cl100k_is_the_default() -> None:
    assert GatewayConfig().llm_tokenizer == "cl100k_base"


def test_a_vocabulary_that_does_not_match_the_published_hash_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Tampered:
        def joinpath(self, _path: str) -> _Tampered:
            return self

        def read_bytes(self) -> bytes:
            return gzip.compress(b"YQ== 0\n")

    llm_tokens._cl100k.cache_clear()
    monkeypatch.setattr(llm_tokens, "files", lambda _package: _Tampered())
    try:
        with pytest.raises(RuntimeError, match="does not match"):
            count_tokens("x")
    finally:
        monkeypatch.undo()
        llm_tokens._cl100k.cache_clear()
