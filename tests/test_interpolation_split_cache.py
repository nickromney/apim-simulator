"""A `$"..."` text that splits whole is split once; one that does not is still split lazily.

The reference is a frozen copy of the lazy splitter from before the cache, so
the oracle does not share the code under test.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.apim_expr import build_expression_context, evaluate_apim_expression
from app.apim_expr_translate import _split_interpolation, interpolation_parts
from app.policy import PolicyRequest


def _reference_advance_quoted(text: str, position: int, quote: str) -> tuple[int, str]:
    if text[position] == "\\":
        return position + 2, quote
    if text[position] == quote:
        return position + 1, ""
    return position + 1, quote


def _reference_end(text: str, start: int) -> int:
    depth, quote, i = 1, "", start
    while i < len(text):
        char = text[i]
        if quote:
            i, quote = _reference_advance_quoted(text, i, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("Unclosed interpolation expression")


def _reference_parts(text: str) -> Iterator[tuple[str, bool]]:
    i = 0
    while i < len(text):
        if text.startswith("{{", i):
            yield "{", False
            i += 2
        elif text.startswith("}}", i):
            yield "}", False
            i += 2
        elif text[i] == "{":
            end = _reference_end(text, i + 1)
            yield text[i + 1 : end], True
            i = end + 1
        else:
            yield text[i], False
            i += 1


def _consume(parts: object) -> tuple[list[tuple[str, bool]], tuple[str, str] | None]:
    """What a caller sees: literal runs joined between holes, then the failure, if any."""
    seen: list[tuple[str, bool]] = []
    try:
        for text, is_expression in parts:  # type: ignore[attr-defined]
            if not is_expression and seen and not seen[-1][1]:
                seen[-1] = (seen[-1][0] + text, False)
            else:
                seen.append((text, is_expression))
    except Exception as exc:  # noqa: BLE001 - the failure is part of what a caller sees
        return seen, (type(exc).__name__, str(exc))
    return seen, None


_TEXTS = [
    '$""',
    '$"plain"',
    '$"a{1 + 1}b{2 + 2}c"',
    '$"{{value}}={1 + 1}"',
    '$"{{{{"',
    '$"n={n + 1} {{ok}}"',
    '$"{context.Request.Headers.GetValueOrDefault("x", "}")}!"',
    '$"{\'}\'}{"{"}"',
    '$"{ {"',
    '$"a{1 + 1"',
    '$"x{1}y{2"',
    '$"}"',
    '$"{a}{b}{c}"',
]


@pytest.mark.parametrize("text", _TEXTS)
def test_the_split_matches_the_lazy_reference(text: str) -> None:
    assert _consume(interpolation_parts(text)) == _consume(_reference_parts(text[2:-1]))
    # Twice: the second read may come from the cache.
    assert _consume(interpolation_parts(text)) == _consume(_reference_parts(text[2:-1]))


def test_only_a_text_that_splits_whole_is_kept() -> None:
    assert _split_interpolation('$"a{1}b"') == (("a", False), ("1", True), ("b", False))
    assert _split_interpolation('$"x{1}y{2"') is None


def _request(body: bytes) -> PolicyRequest:
    return PolicyRequest(method="GET", path="/a", query={}, headers={}, variables={}, body=body)


def test_holes_before_a_fault_still_run_before_the_error() -> None:
    expression = '@($"{context.Request.Body.As<string>()} {context.Request.Method")'
    for _ in range(2):
        request = _request(b"first")
        with pytest.raises(ValueError, match="Unclosed interpolation expression"):
            evaluate_apim_expression(expression, build_expression_context(request))
        assert request.body == b""


def test_a_cached_split_still_evaluates_every_hole_afresh() -> None:
    expression = '@($"[{context.Request.Body.As<string>()}]-{context.Request.Method}")'
    assert evaluate_apim_expression(expression, build_expression_context(_request(b"one"))) == "[one]-GET"
    assert evaluate_apim_expression(expression, build_expression_context(_request(b"two"))) == "[two]-GET"


def test_the_cache_is_bounded_and_evicted_texts_still_split() -> None:
    _split_interpolation.cache_clear()
    try:
        for value in range(1100):
            assert _consume(interpolation_parts(f'$"v{value}{{{value}}}"')) == (
                [(f"v{value}", False), (str(value), True)],
                None,
            )
        assert _split_interpolation.cache_info().currsize == 1024
        assert _consume(interpolation_parts('$"v0{0}"')) == ([("v0", False), ("0", True)], None)
    finally:
        _split_interpolation.cache_clear()
