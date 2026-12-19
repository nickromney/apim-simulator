"""The gateway client skips the cookie jar for a reply that sets no cookie; jars must end as they would have.

A plain `httpx.Cookies` and the gateway's `_CookiesReadOnlyWhenSet` read the
same seeded random replies. With a jar that stores cookies, both must hold the
same cookies afterwards, so skipping a reply loses nothing whatever the jar's
policy; with the gateway's own jar both stay empty. The gateway application's
client must use the skipping class around the no-store jar.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import random

import httpx
import pytest

from app.config import GatewayConfig
from app.egress_security import without_cookie_jar
from app.main import _CookiesReadOnlyWhenSet, create_app

HEADERS = [
    (b"content-type", b"text/plain"),
    (b"Set-Cookie", b"a=1; Path=/"),
    (b"set-cookie", b"b=2; Domain=backend.test; Path=/x"),
    (b"SET-COOKIE", b"c=3; Expires=Wed, 21 Oct 2099 07:28:00 GMT"),
    (b"set-cookie2", b'd=4; Version="1"'),
    (b"set-cookie", b"malformed"),
    (b"set-cookie", b"=novalue; ;;"),
    (b"x-set-cookie", b"e=5"),
    (b"cookie", b"f=6"),
    (b"x-latin", b"caf\xe9"),
]
URLS = ["http://backend.test/x/y", "https://backend.test/", "http://10.0.0.1:8080/z?q=1"]


def _cookies(cookies: httpx.Cookies) -> list[tuple]:
    return sorted((c.name, c.value, c.domain, c.path, c.expires, c.version) for c in cookies.jar)


@pytest.mark.parametrize("seed", range(20))
def test_skipping_replies_without_set_cookie_loses_nothing(seed: int) -> None:
    rng = random.Random(seed)
    plain, skipping = httpx.Cookies(http.cookiejar.CookieJar()), _CookiesReadOnlyWhenSet(http.cookiejar.CookieJar())
    for _ in range(40):
        request = httpx.Request("GET", rng.choice(URLS))
        headers = [rng.choice(HEADERS) for _ in range(rng.randrange(4))]
        response = httpx.Response(200, headers=headers, request=request)
        plain.extract_cookies(response)
        skipping.extract_cookies(response)
        assert _cookies(skipping) == _cookies(plain)


def test_the_gateway_jar_keeps_nothing_and_sees_only_replies_that_set_cookies() -> None:
    jar = without_cookie_jar(httpx.AsyncClient()).cookies.jar
    seen = []
    original = jar.extract_cookies
    jar.extract_cookies = lambda response, request: (seen.append(response), original(response, request))
    cookies = _CookiesReadOnlyWhenSet(jar)
    request = httpx.Request("GET", "http://backend.test/")
    for headers in ([(b"set-cookie", b"a=1")], [(b"x-other", b"1")], [(b"Set-Cookie2", b"b=2")], []):
        cookies.extract_cookies(httpx.Response(200, headers=headers, request=request))
    assert len(seen) == 2
    assert list(jar) == []


def test_the_application_client_uses_the_skipping_cookies() -> None:
    asyncio.run(_application_client_cookies())


async def _application_client_cookies() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as backend:
        application = create_app(config=GatewayConfig(allow_anonymous=True), http_client=backend)
        async with application.router.lifespan_context(application):
            client = application.state.http_client
            assert type(client.cookies) is _CookiesReadOnlyWhenSet
            assert isinstance(client.cookies.jar._policy, http.cookiejar.DefaultCookiePolicy)
            assert not client.cookies.jar._policy.set_ok(None, None)
