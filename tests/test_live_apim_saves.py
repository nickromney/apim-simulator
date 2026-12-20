"""What a live APIM accepts and refuses when a resource is added, changed or removed.

Observed on a Developer-tier service on 2026-12-08 through management API
2024-05-01. The messages are Azure's own.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

ADMIN = "/apim/management"


@pytest.fixture
def client() -> Iterator[TestClient]:
    config = GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True))
    with TestClient(create_app(config=config)) as running:
        running.headers.update(OPERATOR)
        yield running


def _put(client: TestClient, path: str, body: dict | None = None, **headers: str) -> httpx.Response:
    return client.put(f"{ADMIN}/{path}", json=body, headers=headers)


def _made(client: TestClient, path: str, body: dict) -> None:
    saved = _put(client, path, body)
    assert saved.status_code == 200, saved.text


def _refused(response: httpx.Response, message: str) -> None:
    assert (response.status_code, response.json()["detail"]) == (400, message)


def _api(api_id: str, **more: object) -> dict:
    return {"name": api_id, "path": api_id, "upstream_base_url": "http://192.0.2.1", **more}


def _user(email: str = "ada@example.com", **more: object) -> dict:
    return {"email": email, "first_name": "Ada", "last_name": "L", **more}


# --- values Azure refuses -----------------------------------------------------


@pytest.mark.parametrize(("scheme", "field"), [("Header", "versionHeaderName"), ("Query", "versionQueryName")])
def test_a_version_set_names_where_its_version_is_sent(client: TestClient, scheme: str, field: str) -> None:
    refused = _put(client, "api-version-sets/v", {"display_name": "v", "versioning_scheme": scheme})
    _refused(refused, f"'{field}' should not be empty.")


@pytest.mark.parametrize("url", ["not a url", "/relative", "ftp://192.0.2.1", "http://"])
def test_an_api_needs_an_absolute_web_service_url(client: TestClient, url: str) -> None:
    _refused(_put(client, "apis/a", _api("a", upstream_base_url=url)), "Invalid value of the Web service URL")


def test_an_api_may_have_no_web_service_url(client: TestClient) -> None:
    _made(client, "apis/a", _api("a", upstream_base_url=""))


def test_an_unknown_protocol_is_refused(client: TestClient) -> None:
    refused = _put(client, "apis/a", _api("a", protocols=["ftp"]))
    assert refused.status_code == 400 and "ftp" in refused.json()["detail"]


@pytest.mark.parametrize("url", ["nope", "ftp://192.0.2.1", "http://192.0.2.1/?q=1"])
def test_a_backend_needs_an_absolute_url_without_a_query(client: TestClient, url: str) -> None:
    _refused(
        _put(client, "backends/b", {"url": url}),
        "Value should represent absolute URL without query strings and have fabric, http, https, ws or wss scheme",
    )


def test_a_named_value_has_a_plain_name_and_a_value(client: TestClient) -> None:
    _refused(
        _put(client, "named-values/n", {"display_name": "has space", "value": "x"}),
        "NamedValue (display name) may contain only letters, digits, periods, dashes and underscores.",
    )
    _refused(
        _put(client, "named-values/n", {"display_name": "n", "value": ""}),
        "NamedValue Value should be between 1 and 4096 characters long.",
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"email": "nope"}, "Invalid email format"),
        ({"email": None}, "Email is required"),
        ({"first_name": None}, "First name is required"),
        ({"last_name": None}, "Last name is required"),
    ],
)
def test_a_user_needs_an_email_and_both_names(client: TestClient, change: dict, message: str) -> None:
    _refused(_put(client, "users/u", {**_user(), **change}), message)


def test_a_value_the_configuration_cannot_hold_is_refused_rather_than_crashing(client: TestClient) -> None:
    # Azure's words for a backend with no URL (2026-12-11).
    _refused(_put(client, "backends/b", {"url": ""}), "'url' should not be empty.")


# --- duplicates ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["orders", "ORDERS", "/orders/"])
def test_two_apis_cannot_share_a_path(client: TestClient, path: str) -> None:
    _made(client, "apis/orders", _api("orders"))
    refused = _put(client, "apis/second", _api("second", path=path))
    assert refused.status_code == 400
    assert "unless it's a part of the same version set" in refused.json()["detail"]
    _made(client, "apis/second", _api("second", path="orders/sub"))
    _made(client, "apis/orders", _api("orders"))


def test_versions_share_a_path_but_not_a_version(client: TestClient) -> None:
    _made(client, "api-version-sets/v", {"display_name": "v", "versioning_scheme": "Segment"})
    for version in ("v1", "v2"):
        _made(client, f"apis/{version}", _api(version, path="p", api_version_set="v", api_version=version))
    again = _put(client, "apis/v3", _api("v3", path="p", api_version_set="v", api_version="v1"))
    _refused(again, "API with specified version 'v1' already exists")


@pytest.mark.parametrize("template", ["/o/{other}", "/O/{id}", "/o/{id}?x={x}"])
def test_two_operations_cannot_share_a_method_and_template(client: TestClient, template: str) -> None:
    _made(client, "apis/a", _api("a"))
    _made(client, "apis/a/operations/one", {"method": "GET", "url_template": "/o/{id}"})
    for method in ("GET", "get"):
        refused = _put(client, "apis/a/operations/two", {"method": method, "url_template": template})
        _refused(refused, "Operation with the same method and URL template already exists")
    for method, distinct in (("POST", template), ("GET", "/o/{id}/"), ("GET", "/o/literal")):
        _made(client, "apis/a/operations/two", {"method": method, "url_template": distinct})
    _made(client, "apis/a/operations/one", {"method": "GET", "url_template": "/o/{id}"})


@pytest.mark.parametrize(
    ("kind", "body", "clash", "message"),
    [
        ("products", {"name": "Gold"}, {"name": "GOLD"}, "Product with the same name already exists"),
        ("groups", {"name": "Gold"}, {"name": "GOLD"}, "Group with the same name already exists."),
        ("users", _user(), _user("ADA@example.com"), "User with specified identity already exists"),
    ],
)
def test_names_and_emails_are_unique_whatever_their_case(
    client: TestClient, kind: str, body: dict, clash: dict, message: str
) -> None:
    _made(client, f"{kind}/one", body)
    _refused(_put(client, f"{kind}/two", clash), message)
    _made(client, f"{kind}/one", clash)


# --- products and subscriptions -----------------------------------------------


def test_saving_a_product_resets_what_the_body_leaves_out(client: TestClient) -> None:
    full = {"name": "p", "state": "published", "description": "d", "terms": "t", "subscriptions_limit": 3}
    _made(client, "products/p", full)
    _made(client, "tags/t", {"display_name": "t"})
    assert _put(client, "products/p/tags/t").status_code == 200
    saved = _put(client, "products/p", {"name": "p"}).json()
    assert (saved["state"], saved["description"], saved["terms"]) == ("not_published", None, None)
    assert (saved["require_subscription"], saved["subscriptions_limit"]) == (True, None)
    assert client.get(f"{ADMIN}/products/p/tags/t").status_code == 200


def _subscription(client: TestClient, state: str = "active") -> None:
    _made(client, "products/p", {"name": "p", "state": "published"})
    body = {"id": "s", "name": "s", "products": ["p"], "state": state}
    made = client.post(f"{ADMIN}/subscriptions", json=body)
    assert made.status_code == 200, made.text


def test_a_product_with_subscriptions_is_deleted_only_with_them(client: TestClient) -> None:
    _subscription(client)
    _refused(
        client.delete(f"{ADMIN}/products/p"),
        "Product cannot be deleted since it has existing subscriptions. Delete subscriptions before deleting "
        "the product or pass in deleteSubscriptions=true as query param",
    )
    assert client.get(f"{ADMIN}/subscriptions/s").status_code == 200
    assert client.delete(f"{ADMIN}/products/p?deleteSubscriptions=true").status_code == 200
    assert client.get(f"{ADMIN}/subscriptions/s").status_code == 404


def test_deleting_a_products_subscriptions_keeps_one_that_has_another_product(client: TestClient) -> None:
    """Local: an Azure subscription has one scope, but a simulator one may list several products."""
    _subscription(client)
    _made(client, "products/q", {"name": "q", "state": "published"})
    assert client.patch(f"{ADMIN}/subscriptions/s", json={"products": ["p", "q"]}).status_code == 200
    assert client.delete(f"{ADMIN}/products/p?deleteSubscriptions=true").status_code == 200
    assert client.get(f"{ADMIN}/subscriptions/s").json()["products"] == ["q"]


@pytest.mark.parametrize(
    ("scope", "message"), [({"products": ["no"]}, "Product not found"), ({"api_id": "no"}, "API not found")]
)
def test_a_subscription_is_for_something_that_exists(client: TestClient, scope: dict, message: str) -> None:
    _refused(client.post(f"{ADMIN}/subscriptions", json={"id": "x", "name": "x", **scope}), message)
    _refused(_put(client, "subscriptions/x", {"name": "x", **scope}), message)
    _subscription(client)
    _refused(client.patch(f"{ADMIN}/subscriptions/s", json=scope), message)


ALLOWED = {
    "active": {"active", "suspended", "cancelled", "expired"},
    "suspended": {"active", "suspended", "cancelled", "expired"},
    "submitted": {"active", "suspended", "submitted", "rejected", "cancelled"},
    "rejected": {"submitted", "rejected"},
    "cancelled": {"active", "cancelled"},
    "expired": {"active", "expired"},
}


@pytest.mark.parametrize("method", ["PATCH", "PUT"])
@pytest.mark.parametrize("before", ALLOWED)
@pytest.mark.parametrize("after", ALLOWED)
def test_a_subscription_changes_state_only_as_azure_allows(
    client: TestClient, method: str, before: str, after: str
) -> None:
    _subscription(client, before)
    body = {"state": after} if method == "PATCH" else {"name": "s", "products": ["p"], "state": after}
    changed = client.request(method, f"{ADMIN}/subscriptions/s", json=body)
    assert changed.status_code == (200 if after in ALLOWED[before] else 400), changed.text
    kept = client.get(f"{ADMIN}/subscriptions/s").json()["state"]
    assert kept == (after if after in ALLOWED[before] else before)


# --- removing -----------------------------------------------------------------

MISSING = [
    "apis/no",
    "apis/no/operations/no",
    "products/no",
    "subscriptions/no",
    "named-values/no",
    "backends/no",
    "policy-fragments/no",
    "api-version-sets/no",
    "tags/no",
    "groups/no",
    "users/no",
    "schemas/no",
    "apis/a/revisions/9",
    "apis/a/releases/no",
    "products/p/apis/a",
]


@pytest.mark.parametrize("path", MISSING)
def test_deleting_what_is_not_there_succeeds(client: TestClient, path: str) -> None:
    _made(client, "apis/a", _api("a"))
    _made(client, "products/p", {"name": "p"})
    gone = client.delete(f"{ADMIN}/{path}")
    assert (gone.status_code, gone.content) == (204, b"")


def test_deleting_what_is_not_there_still_needs_sign_in(client: TestClient) -> None:
    assert client.delete(f"{ADMIN}/apis/no", headers={"Authorization": ""}).status_code == 401


def test_reading_what_is_not_there_is_still_not_found(client: TestClient) -> None:
    assert client.get(f"{ADMIN}/apis/no").status_code == 404


def test_what_is_in_use_is_refused_with_400(client: TestClient) -> None:
    _made(client, "api-version-sets/v", {"display_name": "v", "versioning_scheme": "Segment"})
    _made(client, "apis/a", _api("a", api_version_set="v", api_version="v1"))
    _made(client, "named-values/n", {"display_name": "n", "value": "x"})
    _made(client, "backends/b", {"url": "http://192.0.2.1"})
    xml = (
        '<policies><inbound><base /><set-backend-service backend-id="b" /><set-header name="X" exists-action="override">'
        "<value>{{n}}</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound>"
        "<on-error><base /></on-error></policies>"
    )
    assert _put(client, "policies/api/a", {"xml": xml}).status_code == 200
    users = "is used by the following entities:\r\n/apis/a;rev=1/policies/policy\r\n"
    _refused(client.delete(f"{ADMIN}/named-values/n"), f"The Api Management Property 'n' {users}")
    _refused(client.delete(f"{ADMIN}/backends/b"), f"Backend 'b' {users}")
    _refused(client.delete(f"{ADMIN}/api-version-sets/v"), "VersionSet cannot be deleted since it has existing APIs.")
    _refused(client.delete(f"{ADMIN}/apis/a/revisions/1"), "Cannot delete the current revision of an API.")


def test_a_pool_member_is_refused_naming_the_pool(client: TestClient) -> None:
    _made(client, "backends/b", {"url": "http://192.0.2.1"})
    _made(client, "backends/pool", {"type": "Pool", "pool": [{"backend_id": "b"}]})
    _refused(
        client.delete(f"{ADMIN}/backends/b"),
        "Backend Entity 'b' is referenced in Backend Pool 'pool' and cannot be deleted.",
    )


# --- ETags --------------------------------------------------------------------

RESOURCES = [
    ("apis/x", _api("x"), _api("x", path="y")),
    ("products/x", {"name": "x"}, {"name": "y"}),
    ("backends/x", {"url": "http://192.0.2.1"}, {"url": "http://192.0.2.2"}),
    ("named-values/x", {"display_name": "x", "value": "1"}, {"display_name": "x", "value": "2"}),
    ("api-version-sets/x", {"display_name": "x", "versioning_scheme": "Segment"}, None),
    ("groups/x", {"name": "x"}, {"name": "y"}),
    ("users/x", _user(), _user(first_name="B")),
    ("tags/x", {"display_name": "x"}, {"display_name": "y"}),
    ("subscriptions/x", {"name": "x", "all_apis": True}, {"name": "y", "all_apis": True}),
]
CHANGED = "Resource was modified since last retrieval."


@pytest.mark.parametrize(("path", "body", "change"), RESOURCES, ids=[row[0] for row in RESOURCES])
def test_a_save_with_an_out_of_date_etag_is_refused(
    client: TestClient, path: str, body: dict, change: dict | None
) -> None:
    created = _put(client, path, body)
    etag = client.get(f"{ADMIN}/{path}").headers["ETag"]
    assert created.headers["ETag"] == etag
    if change is not None:
        changed = _put(client, path, change, **{"If-Match": etag})
        assert changed.status_code == 200, changed.text
        assert changed.headers["ETag"] != etag
    else:
        etag = '"stale"'
    for stale in (
        _put(client, path, body, **{"If-Match": etag}),
        client.delete(f"{ADMIN}/{path}", headers={"If-Match": etag}),
    ):
        assert (stale.status_code, stale.json()["detail"]) == (412, CHANGED)
    assert _put(client, path, body, **{"If-Match": "*"}).status_code == 200
    assert _put(client, path, body).status_code == 200


def test_an_etag_cannot_create(client: TestClient) -> None:
    refused = _put(client, "groups/new", {"name": "new"}, **{"If-Match": '"any"'})
    assert (refused.status_code, refused.json()["detail"]) == (412, "ETag is not allowed when creating a new entity")


def test_an_operation_has_its_own_etag(client: TestClient) -> None:
    _made(client, "apis/a", _api("a"))
    api_etag = client.get(f"{ADMIN}/apis/a").headers["ETag"]
    _made(client, "apis/a/operations/o", {"url_template": "/o"})
    assert client.get(f"{ADMIN}/apis/a").headers["ETag"] == api_etag
    etag = client.get(f"{ADMIN}/apis/a/operations/o").headers["ETag"]
    _made(client, "apis/a/operations/o", {"url_template": "/changed"})
    stale = _put(client, "apis/a/operations/o", {"url_template": "/o"}, **{"If-Match": etag})
    assert (stale.status_code, stale.json()["detail"]) == (412, CHANGED)


def test_an_out_of_date_etag_does_not_get_past_sign_in(client: TestClient) -> None:
    _made(client, "groups/g", {"name": "g"})
    assert _put(client, "groups/g", {"name": "g"}, **{"If-Match": '"x"', "Authorization": ""}).status_code == 401


def test_a_subscription_naming_one_product_twice_goes_with_that_product(client: TestClient) -> None:
    """Local: left behind with no products, it was a product subscription the loader refuses."""
    _made(client, "products/p", {"name": "p", "state": "published"})
    _made(client, "subscriptions/twice", {"id": "twice", "name": "twice", "products": ["p", "p"]})
    assert client.delete(f"{ADMIN}/products/p?deleteSubscriptions=true").status_code == 200
    assert client.get(f"{ADMIN}/subscriptions/twice").status_code == 404
    GatewayConfig.model_validate(client.app.state.gateway_config.model_dump(mode="json"))  # ty: ignore[unresolved-attribute] - TestClient.app is the FastAPI app


def test_a_new_subscription_cannot_take_the_config_key_of_another() -> None:
    """Local: a config file may key a subscription by something other than its ID."""
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "control_plane": {"enabled": True},
            "products": {"p": {"name": "p"}},
            "subscription": {
                "subscriptions": {
                    "legacy-key": {
                        "id": "alice",
                        "name": "alice",
                        "keys": {"primary": "a-1", "secondary": "a-2"},
                        "products": ["p"],
                    }
                }
            },
        }
    )
    with TestClient(create_app(config=config)) as running:
        running.headers.update(OPERATOR)
        made = running.post(f"{ADMIN}/subscriptions", json={"id": "legacy-key", "name": "other", "products": ["p"]})
        assert (made.status_code, made.json()["detail"]) == (409, "Subscription already exists")
        assert running.get(f"{ADMIN}/subscriptions/alice").status_code == 200
