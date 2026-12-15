from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import ApiConfig, GatewayConfig, OperationConfig, ProductConfig
from app.landing_page import wants_html
from app.main import create_app

BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def _api(name: str, *, subscription_required: bool, template: str = "/echo") -> ApiConfig:
    return ApiConfig(
        name=name,
        path=name,
        upstream_base_url="http://upstream",
        subscription_required=subscription_required,
        operations={"op": OperationConfig(name="Op", method="GET", url_template=template)},
    )


def _page(**config) -> str:
    with TestClient(create_app(config=GatewayConfig(allow_anonymous=True, **config))) as client:
        response = client.get("/", headers=BROWSER)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["vary"] == "Accept"
    return response.text


@pytest.mark.parametrize(
    ("accept", "expected"),
    [("*/*", False), ("", False), ("application/json", False), ("text/html;q=0", False), (BROWSER["Accept"], True)],
)
def test_only_a_client_that_names_html_gets_the_page(accept: str, expected: bool) -> None:
    assert wants_html(accept) is expected


def test_the_example_call_prefers_an_operation_that_needs_no_key() -> None:
    page = _page(
        apis={
            "keyed": _api("keyed", subscription_required=True),
            "filled": _api("filled", subscription_required=False, template="/items/{id}"),
            "open": _api("open", subscription_required=False),
        }
    )
    assert "http://testserver/open/echo" in page
    assert "YOUR-KEY" not in page


def test_an_open_product_needs_no_key() -> None:
    api = _api("shop", subscription_required=True)
    api.products = ["free"]
    page = _page(apis={"shop": api}, products={"free": ProductConfig(name="Free", require_subscription=False)})
    assert "YOUR-KEY" not in page


def test_a_keyed_call_shows_a_placeholder_and_never_a_real_key() -> None:
    page = _page(
        apis={"keyed": _api("keyed", subscription_required=True)},
        subscription={"subscriptions": {"s": {"id": "s", "name": "s", "keys": {"primary": "p-k", "secondary": "s-k"}}}},
    )
    assert "Ocp-Apim-Subscription-Key: YOUR-KEY" in page
    assert "p-k" not in page


def test_links_follow_what_is_enabled_and_names_are_escaped() -> None:
    page = _page(service={"display_name": "<script>x</script>"})
    assert "<script>" not in page
    assert "Operator console" not in page
    assert "/apim/portal" not in page
    assert "curl -i &#x27;http://testserver/status-0123456789abcdef&#x27;" in page
