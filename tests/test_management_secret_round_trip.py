"""A management GET followed by a PUT of the same body changes nothing.

GET masks secrets as "***". A client that reads a resource, edits one field and
writes it back must not overwrite the stored secrets with the mask.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.main import create_app
from app.policy_format import as_azure_returns
from app.resource_secrets import BACKEND_SECRETS, LOGGER_SECRETS, mask_secrets, restore_secrets

HEADERS = OPERATOR
BASE = "<policies><inbound><base /></inbound></policies>"
# Authored text that holds the text of a secret named value: a read must give it back as written, in the
# layout a read returns.
LITERAL = as_azure_returns(
    '<policies><inbound><base /><set-header name="x-a" exists-action="override"><value>s3cret</value></set-header></inbound></policies>'
)
BACKEND_URL = "https://user:pw@b.test/x?sig=abc&plain="


def _config() -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "control_plane": {"enabled": True},
            "backends": {
                "b": {
                    "url": BACKEND_URL,
                    "basic_username": "u",
                    "basic_password": "secret-pw",
                    "header_credentials": {"x-key": "hk"},
                    "query_credentials": {"code": "qc"},
                    "authorization_scheme": "Bearer",
                    "authorization_parameter": "tok",
                }
            },
            "named_values": {
                "nv": {"display_name": "nv", "value": "s3cret", "secret": True},
                "plain": {"display_name": "plain", "value": "p"},
            },
            "loggers": {
                "ai": {
                    "logger_type": "applicationInsights",
                    "application_insights": {
                        "connection_string": "InstrumentationKey=abc",
                        "instrumentation_key": "ik",
                    },
                },
                "eh": {
                    "logger_type": "azureEventHub",
                    "eventhub": {"name": "hub", "connection_string": "Endpoint=sb://x"},
                },
            },
            "products": {
                "gold": {"name": "Gold", "description": "d", "groups": ["devs"], "tags": ["blue"], "policies_xml": BASE}
            },
            "tags": {"blue": {"display_name": "Blue"}},
            "groups": {"devs": {"id": "devs", "name": "Devs", "description": "x", "users": ["ada"]}},
            "users": {
                "ada": {
                    "id": "ada",
                    "email": "ada@example.test",
                    "name": "Ada L",
                    "first_name": "Ada",
                    "last_name": "L",
                }
            },
            "api_version_sets": {
                "v": {
                    "display_name": "V",
                    "description": "d",
                    "versioning_scheme": "Header",
                    "version_header_name": "v",
                }
            },
            # Already in the layout a read returns, so writing the read back stores the same text.
            "policy_fragments": {
                "frag": as_azure_returns("<set-header name='a' exists-action='override'><value>1</value></set-header>")
            },
            "subscription": {
                "subscriptions": {
                    "s": {"id": "s", "name": "s", "keys": {"primary": "pk", "secondary": "sk"}, "products": ["gold"]}
                }
            },
            "apis": {
                "chat": {
                    "subscription_required": False,
                    "name": "chat",
                    "path": "chat",
                    "upstream_base_url": "http://u.test",
                    "backend": "b",
                    "products": ["gold"],
                    "tags": ["blue"],
                    "api_version_set": "v",
                    "api_version": "1",
                    "description": "desc",
                    "policies_xml": LITERAL,
                    "operations": {
                        "post": {
                            "name": "post",
                            "method": "POST",
                            "url_template": "/x",
                            "description": "od",
                            "tags": ["blue"],
                            "policies_xml": BASE,
                        }
                    },
                }
            },
        }
    )


def _stored(app: Any) -> dict[str, Any]:
    snapshot = json.loads(app.state.gateway_config.model_dump_json())
    snapshot.pop("routes", None)  # rebuilt from the APIs on every write
    return snapshot


@pytest.mark.parametrize(
    "path",
    [
        "backends/b",
        "named-values/nv",
        "named-values/plain",
        "loggers/ai",
        "loggers/eh",
        "products/gold",
        "subscriptions/s",
        "tags/blue",
        "groups/devs",
        "users/ada",
        "api-version-sets/v",
        "apis/chat",
        "apis/chat/operations/post",
        "policy-fragments/frag",
        # Authored text, which the console reads and writes back: not masked, plain or effective.
        "policies/api/chat",
    ],
)
def test_get_then_put_of_the_same_body_changes_nothing(path: str) -> None:
    app = create_app(config=_config())
    with TestClient(app) as client:
        before = _stored(app)
        read = client.get(f"/apim/management/{path}", headers=HEADERS)
        written = client.put(f"/apim/management/{path}", headers=HEADERS, json=read.json())
        after = _stored(app)

    assert read.status_code == 200, read.text
    assert written.status_code == 200, written.text
    assert after == before


def test_the_effective_policy_is_authored_text_too() -> None:
    with TestClient(create_app(config=_config())) as client:
        text = client.get("/apim/management/policies/api/chat?effective=true", headers=HEADERS).text

    assert "s3cret" in text and "***" not in text


def test_backend_get_never_shows_a_secret() -> None:
    with TestClient(create_app(config=_config())) as client:
        text = client.get("/apim/management/backends/b", headers=HEADERS).text

    for secret in ("pw", "abc", "secret-pw", "hk", "qc", "tok"):
        assert f'"{secret}"' not in text and f":{secret}@" not in text and f"={secret}" not in text


def test_backend_edit_keeps_secrets_the_body_left_masked() -> None:
    app = create_app(config=_config())
    with TestClient(app) as client:
        body = client.get("/apim/management/backends/b", headers=HEADERS).json()
        body["url"] = body["url"].replace("b.test", "moved.test")
        body["header_credentials"]["x-key"] = "rotated"
        written = client.put("/apim/management/backends/b", headers=HEADERS, json=body)
        backend = app.state.gateway_config.backends["b"]

    assert written.status_code == 200, written.text
    assert backend.url == "https://user:pw@moved.test/x?sig=abc&plain="
    assert backend.header_credentials == {"x-key": "rotated"}
    assert backend.query_credentials == {"code": "qc"}
    assert backend.basic_password == "secret-pw"


def test_logger_edit_keeps_the_connection_string_and_accepts_a_new_one() -> None:
    app = create_app(config=_config())
    with TestClient(app) as client:
        body = client.get("/apim/management/loggers/eh", headers=HEADERS).json()
        body["description"] = "edited"
        kept = client.put("/apim/management/loggers/eh", headers=HEADERS, json=body)
        after_edit = app.state.gateway_config.loggers["eh"]
        body["eventhub"]["connection_string"] = "Endpoint=sb://rotated"
        rotated = client.put("/apim/management/loggers/eh", headers=HEADERS, json=body)
        after_rotation = app.state.gateway_config.loggers["eh"]

    assert kept.status_code == 200, kept.text
    assert after_edit.description == "edited"
    assert after_edit.eventhub.connection_string == "Endpoint=sb://x"
    assert rotated.status_code == 200, rotated.text
    assert after_rotation.eventhub.connection_string == "Endpoint=sb://rotated"
    assert "rotated" not in rotated.text


def test_a_mask_with_nothing_stored_is_refused_rather_than_saved() -> None:
    with TestClient(create_app(config=_config())) as client:
        new_logger = client.put(
            "/apim/management/loggers/fresh",
            headers=HEADERS,
            json={"logger_type": "azureEventHub", "eventhub": {"name": "hub", "connection_string": "***"}},
        )
        new_backend = client.put(
            "/apim/management/backends/fresh",
            headers=HEADERS,
            json={"url": "https://fresh.test", "basic_username": "u", "basic_password": "***"},
        )

    assert new_logger.status_code == 400, new_logger.text
    assert new_backend.status_code == 400, new_backend.text


def test_masking_and_restoring_are_inverse_for_each_shape() -> None:
    backend = _config().backends["b"].model_dump(mode="json")
    logger = _config().loggers["ai"].model_dump(mode="json")

    for shape, stored in ((BACKEND_SECRETS, backend), (LOGGER_SECRETS, logger)):
        masked = mask_secrets(shape, stored)
        assert masked != stored
        assert restore_secrets(shape, masked, stored) == stored
