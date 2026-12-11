"""The original request URL is parsed once and shared between expression contexts.

`_reference_parse` is the parser as it was before the cache. Every URL is
parsed more times than the cache holds entries, and each result, or the error
raised, has to equal the reference. A caller changing one result must not
change the next.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import pytest

from app.apim_expr import _ExpressionUrl
from app.apim_expr_runtime import ExpressionMap

URLS = [
    "",
    "https://api.example.test/orders/7?expand=a&expand=b&empty=&Expand=c",
    "http://api.example.test:8080/orders",
    "http://api.example.test:80/orders",
    "https://api.example.test:notaport/orders",
    "https://api.example.test:99999/orders",
    "https://[::1]:8443/v6?x=1",
    "https://[broken/v6",
    "//no-scheme.test/path?q=1",
    "/relative/only?q=%20space+plus",
    "?only=query",
    "ftp://user:secret@files.test/a;params?b#fragment",
    "https://API.Example.TEST/Mixed?Case=Kept",
    "not a url",
]


def _reference_parse(url: str, *, fallback_path: str, fallback_host: str) -> dict[str, Any]:
    parts = urlsplit(url) if url else None
    scheme = (parts.scheme if parts else "") or "https"
    query_string = parts.query if parts else ""
    try:
        explicit_port = parts.port if parts else None
    except ValueError:
        explicit_port = None
    return {
        "Scheme": scheme,
        "Host": fallback_host or ((parts.hostname or "") if parts else ""),
        "Port": explicit_port or (80 if scheme == "http" else 443),
        "Path": (parts.path if parts else "") or fallback_path,
        # Rebuilt from the values, so a bare key reads `b=`.
        "QueryString": "?" + "&".join(f"{k}={v}" for k, vs in _raw_pairs(query_string).items() for v in vs)
        if _raw_pairs(query_string)
        else "",
        # Values still percent-encoded, as a live gateway gave them (2026-12-11).
        "Query": dict(ExpressionMap(_raw_pairs(query_string))),
    }


def _raw_pairs(query_string: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for pair in filter(None, query_string.split("&")):
        name, _, value = pair.partition("=")
        values.setdefault(name, []).append(value)
    return values


def _outcome(parse, url: str, **fallbacks: str) -> Any:
    try:
        parsed = parse(url, **fallbacks)
    except ValueError as exc:
        return ("ValueError", str(exc))
    if isinstance(parsed, _ExpressionUrl):
        fields = ("Scheme", "Host", "Port", "Path", "QueryString")
        return {**{name: getattr(parsed, name) for name in fields}, "Query": dict(parsed.Query)}
    return parsed


@pytest.mark.parametrize("fallback_host", ["", "gateway.test"])
@pytest.mark.parametrize("fallback_path", ["", "/fallback"])
def test_cached_parse_equals_the_uncached_parser_across_eviction(fallback_host: str, fallback_path: str) -> None:
    urls = URLS + [f"https://api.example.test/orders/{index}?page={index}&page=again" for index in range(1500)]
    fallbacks = {"fallback_path": fallback_path, "fallback_host": fallback_host}
    for _ in range(2):
        for url in urls:
            assert _outcome(_ExpressionUrl.parse, url, **fallbacks) == _outcome(_reference_parse, url, **fallbacks)


def test_one_parse_result_cannot_change_the_next() -> None:
    url = "https://api.example.test/orders?expand=a&expand=b"
    first = _ExpressionUrl.parse(url, fallback_path="/", fallback_host="")
    first.Query["expand"].append("added by an expression")
    first.Query["new"] = ["key"]

    second = _ExpressionUrl.parse(url, fallback_path="/", fallback_host="")

    assert dict(second.Query) == {"expand": ["a", "b"]}
    assert second.Query is not first.Query
