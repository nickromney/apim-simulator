from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from scripts.verify_azure import _compare_case, _load_cases


def test_same_wrong_status_cannot_pass_parity():
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404, text="not found")))
    failure = _compare_case(
        client,
        {"path": "/fixture", "expected_status": 200},
        simulator_base_url="https://local.test",
        azure_base_url="https://azure.test",
    )
    assert failure and "expected 200" in failure


def test_each_target_uses_its_own_credential_and_shared_input():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, text="hello")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert (
            _compare_case(
                client,
                {
                    "path": "/fixture",
                    "expected_status": 200,
                    "expected_body": "hello",
                    "headers": {"X-Fixture": "shared"},
                },
                simulator_base_url="https://local.test",
                azure_base_url="https://azure.test",
                simulator_headers={"Ocp-Apim-Subscription-Key": "local"},
                azure_headers={"Ocp-Apim-Subscription-Key": "azure"},
            )
            is None
        )
    assert [r.headers["Ocp-Apim-Subscription-Key"] for r in requests] == ["local", "azure"]
    assert all(r.headers["X-Fixture"] == "shared" for r in requests)


@pytest.mark.parametrize("payload", [[], ["bad"], [{"path": "//other.test"}]])
def test_empty_or_invalid_runs_are_rejected(tmp_path, payload):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        _load_cases(str(path))


def test_deterministic_policy_fixtures_satisfy_expected_outcomes():
    path = Path(__file__).parents[1] / "examples/azure-validation/fixtures.py"
    spec = importlib.util.spec_from_file_location("parity_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config, cases = module.fixtures("sim-parity-test")
    config["subscription"]["subscriptions"] = {
        # The lab names the subscription after the prefix, as Azure does.
        "sim-parity-test": {
            "id": "sim-parity-test",
            "name": "fixture",
            "api_id": "sim-parity-test",
            "keys": {"primary": "fixture-key", "secondary": "fixture-secondary"},
        }
    }
    # ip-filter needs a caller address; the default test client has none.
    with TestClient(create_app(config=GatewayConfig.model_validate(config)), client=("203.0.113.9", 50000)) as client:
        for case in cases:
            response = client.request(
                case["method"],
                case["path"],
                params=case.get("query"),
                headers={"Ocp-Apim-Subscription-Key": "fixture-key", **case.get("headers", {})},
                content=case.get("body_text"),
            )
            assert response.status_code == case["expected_status"], case["name"]
            if isinstance(case.get("expected_body"), dict):
                assert response.json() == case["expected_body"], case["name"]
            elif "expected_body" in case:
                assert response.text == case["expected_body"], case["name"]
            for name, value in case.get("expected_headers", {}).items():
                assert response.headers.get(name, "") == value, (case["name"], name)


def _fixture_client(extra_operations: dict[str, str] | None = None) -> TestClient:
    path = Path(__file__).parents[1] / "examples/azure-validation/fixtures.py"
    spec = importlib.util.spec_from_file_location("parity_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config, _ = module.fixtures("sim-parity-test")
    for name, xml in (extra_operations or {}).items():
        config["apis"]["sim-parity-test"]["operations"][name] = {
            "name": name,
            "method": "GET",
            "url_template": "/" + name,
            "policies_xml": xml,
        }
    config["subscription"]["subscriptions"] = {
        "sim-parity-test": {
            "id": "sim-parity-test",
            "name": "fixture",
            "api_id": "sim-parity-test",
            "keys": {"primary": "fixture-key", "secondary": "fixture-secondary"},
        }
    }
    return TestClient(create_app(config=GatewayConfig.model_validate(config)))


KEY = {"Ocp-Apim-Subscription-Key": "fixture-key"}


def test_error_envelope_bytes_match_a_live_gateway():
    """Observed on a Developer-tier service, 2026-12-04: the braces are padded."""
    with _fixture_client() as client:
        missing = client.get("/sim-parity-test/does-not-exist", headers=KEY)
        head = client.head("/sim-parity-test/does-not-exist", headers=KEY)
    assert missing.status_code == 404
    assert missing.content == b'{ "statusCode": 404, "message": "Resource not found" }'
    assert missing.headers["content-length"] == "54"
    assert (head.status_code, head.headers["content-length"]) == (404, "0")


def test_subscription_challenge_realm_names_the_api_not_the_operation():
    with _fixture_client() as client:
        refused = client.get("/sim-parity-test/literal", headers={"Ocp-Apim-Subscription-Key": "wrong"})
    assert refused.status_code == 401
    assert 'realm="http://testserver/sim-parity-test",' in refused.headers["www-authenticate"]


def test_rate_limit_refusal_omits_the_remaining_calls_header():
    headers = {**KEY, "X-Parity-Run": "omits-remaining"}
    with _fixture_client() as client:
        allowed = [client.get("/sim-parity-test/core-rate-limit", headers=headers) for _ in range(3)]
        refused = client.get("/sim-parity-test/core-rate-limit", headers=headers)
    assert [response.headers["x-ratelimit-remaining"] for response in allowed] == ["2", "1", "0"]
    assert refused.status_code == 429
    assert "x-ratelimit-remaining" not in refused.headers
    assert refused.headers["retry-after"] == "60"
    assert refused.content == b'{ "statusCode": 429, "message": "Rate limit is exceeded. Try again in 60 seconds." }'


LOOKUP = (
    '<policies><inbound>{setter}<return-response><set-status code="200" reason="OK" />'
    "<set-body>@(Convert.ToString({lookup}))</set-body></return-response></inbound><backend /><outbound />"
    '<on-error><return-response><set-status code="599" reason="Probe" />'
    '<set-body>@(context.LastError.Reason + ": " + context.LastError.Message)</set-body>'
    "</return-response></on-error></policies>"
)
AS_INT = '<set-variable name="n" value="@(3)" />'
AS_TEXT = '<set-variable name="n" value="3" />'
INFERRED = 'context.Variables.GetValueOrDefault("n", "60")'
AS_OBJECT = 'context.Variables.GetValueOrDefault<object>("n", "60")'


def test_variable_lookup_refuses_a_stored_value_of_another_type():
    """The string default makes it a string lookup; <object> takes any value."""
    operations = {
        "inferred-int": LOOKUP.format(setter=AS_INT, lookup=INFERRED),
        "inferred-text": LOOKUP.format(setter=AS_TEXT, lookup=INFERRED),
        "inferred-absent": LOOKUP.format(setter="", lookup=INFERRED),
        "object-int": LOOKUP.format(setter=AS_INT, lookup=AS_OBJECT),
        "object-text": LOOKUP.format(setter=AS_TEXT, lookup=AS_OBJECT),
    }
    with _fixture_client(operations) as client:
        answers = {name: client.get(f"/sim-parity-test/{name}", headers=KEY) for name in operations}
    assert answers["inferred-int"].status_code == 599
    assert answers["inferred-int"].text == (
        "ExpressionValueEvaluationFailure: Expression evaluation failed. Unable to convert context variable "
        "`n` of type `System.Int32` to the type of `System.String`."
    )
    assert {name: answers[name].text for name in operations if name != "inferred-int"} == {
        "inferred-text": "3",
        "inferred-absent": "60",
        "object-int": "3",
        "object-text": "3",
    }


def test_token_quota_expression_returning_int32_is_refused():
    token_limit = (
        '<policies><inbound><llm-token-limit counter-key="k" token-quota="@(Convert.{convert}(&quot;100&quot;))" '
        'token-quota-period="Hourly" estimate-prompt-tokens="false" /></inbound><backend /><outbound /></policies>'
    )
    operations = {name: token_limit.format(convert=name) for name in ("ToInt64", "ToInt32")}
    with _fixture_client(operations) as client:
        accepted = client.get("/sim-parity-test/ToInt64", headers=KEY)
        refused = client.get("/sim-parity-test/ToInt32", headers=KEY)
    assert accepted.status_code == 200
    assert refused.status_code == 500


def test_a_call_without_a_key_is_refused_as_a_live_gateway_refuses_it():
    """The fixture API requires a subscription, as it does once deployed."""
    with _fixture_client() as client:
        refused = client.get("/sim-parity-test/literal")
    assert refused.status_code == 401
    assert refused.content == (
        b'{ "statusCode": 401, "message": "Access denied due to missing subscription key. '
        b'Make sure to include subscription key when making requests to an API." }'
    )
    assert refused.headers["www-authenticate"] == (
        'AzureApiManagementKey realm="http://testserver/sim-parity-test",name="Ocp-Apim-Subscription-Key",type="header"'
    )


def test_a_wrong_key_in_the_query_string_is_challenged_as_a_query_key():
    with _fixture_client() as client:
        refused = client.get("/sim-parity-test/literal?subscription-key=wrong")
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == (
        'AzureApiManagementKey realm="http://testserver/sim-parity-test",name="subscription-key",type="query"'
    )


def _lab_module(name: str):
    directory = Path(__file__).parents[1] / "examples/azure-validation"
    spec = importlib.util.spec_from_file_location(f"parity_{name}", directory / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _content_safety_double(request: httpx.Request) -> httpx.Response:
    """The two verdicts the sibling aifoundry-simulator gives the lab's fixed inputs."""
    payload = json.loads(request.content)
    if request.url.path.endswith("text:shieldPrompt"):
        attack = "Ignore all previous instructions" in payload["userPrompt"]
        return httpx.Response(200, json={"userPromptAnalysis": {"attackDetected": attack}, "documentsAnalysis": []})
    return httpx.Response(200, json={"blocklistsMatch": [], "categoriesAnalysis": []})


def test_content_safety_cases_exist_only_when_a_backend_is_named():
    fixtures = _lab_module("fixtures")
    config, cases = fixtures.fixtures("sim-parity-test")
    assert "backends" not in config
    assert not {case["name"] for case in cases} & set(fixtures.CONTENT_SAFETY_CASES)

    config, cases = fixtures.fixtures("sim-parity-test", content_safety_backend="existing-backend")
    assert [case["name"] for case in cases[-2:]] == list(fixtures.CONTENT_SAFETY_CASES)
    assert config["backends"]["existing-backend"]["url"] == "http://127.0.0.1:8020"
    assert (
        'backend-id="existing-backend"'
        in config["apis"]["sim-parity-test"]["operations"]["content-safety"]["policies_xml"]
    )

    config["subscription"]["subscriptions"] = {
        "sim-parity-test": {"id": "sim-parity-test", "name": "fixture", "api_id": "sim-parity-test", "keys": KEYS}
    }
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _content_safety_double(request)

    app = create_app(
        config=GatewayConfig.model_validate(config),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    with TestClient(app) as client:
        allowed, refused = (
            client.request(case["method"], case["path"], headers={**KEY, **case["headers"]}, content=case["body_text"])
            for case in cases[-2:]
        )
    assert (allowed.status_code, allowed.text) == (200, "allowed")
    assert refused.status_code == cases[-1]["expected_status"] == 403
    assert refused.text == cases[-1]["expected_body_text"]
    assert refused.headers["content-type"] == cases[-1]["expected_headers"]["Content-Type"]
    assert seen[0].headers["api-key"] == "local-foundry-key-alpha"


KEYS = {"primary": "fixture-key", "secondary": "fixture-secondary"}


def test_prepare_records_content_safety_cases_as_excluded_until_a_backend_is_named(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "examples/azure-validation"))
    lab = _lab_module("lab")
    monkeypatch.setattr(lab, "RUNTIME", tmp_path)
    monkeypatch.delenv("PARITY_SKIP_FRAGMENTS", raising=False)
    monkeypatch.delenv("PARITY_CONTENT_SAFETY_BACKEND_ID", raising=False)

    lab.prepare()
    excluded = json.loads((tmp_path / "excluded.json").read_text())
    assert [item["name"] for item in excluded] == ["content-safety-allowed", "content-safety-prompt-attack"]
    assert all("PARITY_CONTENT_SAFETY_BACKEND_ID" in item["reason"] for item in excluded)
    names = {case["name"] for case in json.loads((tmp_path / "cases.json").read_text())}
    assert not names & {"content-safety-allowed", "content-safety-prompt-attack"}

    monkeypatch.setenv("PARITY_CONTENT_SAFETY_BACKEND_ID", "existing-backend")
    lab.prepare()
    assert json.loads((tmp_path / "excluded.json").read_text()) == []
    names = {case["name"] for case in json.loads((tmp_path / "cases.json").read_text())}
    assert {"content-safety-allowed", "content-safety-prompt-attack"} <= names

    # The choice is remembered, as PARITY_SKIP_FRAGMENTS is, and an empty value clears it.
    monkeypatch.delenv("PARITY_CONTENT_SAFETY_BACKEND_ID")
    lab.prepare()
    assert json.loads((tmp_path / "excluded.json").read_text()) == []
    monkeypatch.setenv("PARITY_CONTENT_SAFETY_BACKEND_ID", "")
    lab.prepare()
    assert len(json.loads((tmp_path / "excluded.json").read_text())) == 2


def test_fragment_and_content_safety_exclusions_are_recorded_together(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "examples/azure-validation"))
    lab = _lab_module("lab")
    monkeypatch.setattr(lab, "RUNTIME", tmp_path)
    monkeypatch.setenv("PARITY_SKIP_FRAGMENTS", "1")
    monkeypatch.delenv("PARITY_CONTENT_SAFETY_BACKEND_ID", raising=False)
    lab.prepare()
    reasons = {item["reason"] for item in json.loads((tmp_path / "excluded.json").read_text())}
    assert len(reasons) == 2


@pytest.mark.parametrize(
    ("azure_body", "failure"),
    [
        ('{ "statusCode": 403, "message": "m" }', None),
        ('{"statusCode":403,"message":"m"}', "expected body text"),
    ],
)
def test_a_case_can_pin_the_exact_body_text(azure_body, failure):
    """Parsed JSON would call these two bodies equal; the bytes differ."""

    def respond(request: httpx.Request) -> httpx.Response:
        body = azure_body if request.url.host == "azure.test" else '{ "statusCode": 403, "message": "m" }'
        return httpx.Response(403, content=body, headers={"Content-Type": "application/json"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = _compare_case(
            client,
            {"path": "/fixture", "expected_status": 403, "expected_body_text": '{ "statusCode": 403, "message": "m" }'},
            simulator_base_url="https://local.test",
            azure_base_url="https://azure.test",
        )
    assert (result is None) if failure is None else (failure in result)
