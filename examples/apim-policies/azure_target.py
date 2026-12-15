"""A live APIM, driven through the calls the policy guide journeys make to the simulator.

The journeys speak the simulator's management API. `LiveClient` stands in for
the httpx.Client they expect: a management path becomes the equivalent Azure
Resource Manager call, and any other path goes to the live gateway. A call
with no Azure counterpart raises `NotOnAzure`. `live.py` runs the journeys
through it.

Environment:
    AZURE_APIM_SERVICE_ID      resource ID of the service, /subscriptions/.../service/<name>
    AZURE_APIM_GATEWAY_URL     the gateway, e.g. https://<name>.azure-api.net
    AZURE_APIM_RESOLVE_TO      optional address to connect to instead of resolving the
                               gateway's name: the local end of a tunnel to an internal gateway
    AZURE_APIM_BACKEND_URL     the mock backend as the gateway reaches it
    AZURE_APIM_BROKER_URL      optional: the pub/sub companion as the gateway reaches it
    AZURE_APIM_SETTLE_SECONDS  wait after a management write before calling the gateway (12)

The ARM token comes from the signed-in Azure CLI.
"""

from __future__ import annotations

import os
import re
import secrets
import socket
import subprocess
import time
from urllib.parse import parse_qsl, urlsplit

import httpx

API_VERSION = "2024-05-01"
DEBUG_API_VERSION = "2023-05-01-preview"
GRAPHQL_SCHEMA_TYPE = "application/vnd.ms-azure-apim.graphql.schema"


class Arm:
    def __init__(self) -> None:
        token = subprocess.check_output(
            [
                "az",
                "account",
                "get-access-token",
                "--resource",
                "https://management.azure.com/",
                "--query",
                "accessToken",
                "-o",
                "tsv",
            ],
            text=True,
        ).strip()
        self.base = "https://management.azure.com" + os.environ["AZURE_APIM_SERVICE_ID"].rstrip("/")
        self.client = httpx.Client(headers={"Authorization": "Bearer " + token}, timeout=120)

    def call(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        params: dict | None = None,
        version: str = API_VERSION,
        ok: tuple[int, ...] = (),
    ) -> httpx.Response:
        headers = {"If-Match": "*"} if method in {"DELETE", "PUT"} else {}
        for attempt in range(5):
            response = self.client.request(
                method,
                self.base + path,
                params={"api-version": version, **(params or {})},
                json=payload,
                headers=headers,
            )
            if response.status_code != 503 or method == "POST":
                break
            time.sleep(5 * (attempt + 1))  # a Developer tier service times out now and then
        if response.is_error and response.status_code not in ok:
            raise RuntimeError(f"ARM {method} {path} -> {response.status_code}: {response.text[:600]}")
        operation = response.headers.get("azure-asyncoperation") or (
            response.headers.get("location") if response.status_code == 202 else None
        )
        for _ in range(90 if operation and method in {"PUT", "DELETE"} else 0):
            status = self.client.get(operation)
            is_json = "application/json" in status.headers.get("content-type", "")
            state = "InProgress" if status.status_code == 202 else status.json().get("status") if is_json else None
            if state == "Failed":
                raise RuntimeError(f"ARM {method} {path} failed asynchronously: {status.text[:600]}")
            if state != "InProgress":
                break
            time.sleep(2)
        return response

    def put(self, path: str, payload: dict, **more) -> dict:
        response = self.call("PUT", path, payload, **more)
        return response.json() if "json" in response.headers.get("content-type", "") else {}

    def get(self, path: str, **more) -> dict:
        response = self.call("GET", path, **more)
        if "json" in response.headers.get("content-type", ""):
            return response.json()
        return {"properties": {"value": response.text.lstrip("\ufeff")}}

    def delete(self, path: str, **more) -> None:
        self.call("DELETE", path, ok=(404,), **more)

    def post(self, path: str, payload: dict | None = None, **more) -> dict:
        response = self.call("POST", path, payload, **more)
        return response.json() if "json" in response.headers.get("content-type", "") else {}


def gateway() -> httpx.Client:
    """A client for the gateway; with AZURE_APIM_RESOLVE_TO its connections end at that address."""
    url = os.environ["AZURE_APIM_GATEWAY_URL"].rstrip("/")
    host, address = urlsplit(url).hostname, os.environ.get("AZURE_APIM_RESOLVE_TO")
    if address and not getattr(socket, "_apim_journey_patched", False):
        resolve = socket.getaddrinfo
        socket.getaddrinfo = lambda name, *rest, **more: resolve(address if name == host else name, *rest, **more)
        socket._apim_journey_patched = True  # type: ignore[attr-defined]
    return httpx.Client(base_url=url, timeout=60, trust_env=False)


class NotOnAzure(Exception):
    """The journey used something only the simulator has."""


def rewrite_hosts(text: str) -> str:
    """Point the lab's container names at the services the live gateway can reach."""
    backend = os.environ["AZURE_APIM_BACKEND_URL"].rstrip("/")
    broker = os.environ.get("AZURE_APIM_BROKER_URL", "http://policy-broker:8081").rstrip("/")
    unreachable = backend.rsplit(":", 1)[0] + ":1"
    return (
        text.replace("http://mock-backend:8080", backend)
        .replace("http://policy-broker:8081", broker)
        .replace("http://mock-backend:1", unreachable)
    )


def _response(status: int, body, url: str = "https://management.invalid/") -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("GET", url))


class LiveClient:
    is_azure = True  # journeys skip the steps only the simulator can show

    def __init__(self) -> None:
        self.arm = Arm()
        self.gateway = gateway()
        self.headers = httpx.Headers()
        self.last_write = 0.0
        self.created: list[str] = []
        self.log: list[str] = []
        self.settle_seconds = float(os.environ.get("AZURE_APIM_SETTLE_SECONDS", "12"))

    # --- the httpx.Client surface the journeys use -------------------------------

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        if path.startswith("/apim/management/"):
            target = path.removeprefix("/apim/management/")
            try:
                return self._manage(method.upper(), target, kwargs.get("json"))
            except RuntimeError as error:  # ARM refused: hand the journey an error response
                match = re.search(r"-> (\d{3}): (.*)", str(error), re.S)
                status = int(match.group(1)) if match else 500
                self.log.append(f"ARM refused {method} {target}: {str(error)[:1500]}")
                return _response(status, {"detail": match.group(2) if match else str(error)})
        if path == "/apim/health":
            return _response(200, {"status": "healthy"})
        wait = self.last_write + self.settle_seconds - time.time()
        if wait > 0:
            time.sleep(wait)
        if kwargs.get("json", "") is None:
            kwargs.pop("json")
        return self.gateway.request(method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.request("PUT", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)

    # --- management translation ---------------------------------------------------

    def _wrote(self) -> None:
        self.last_write = time.time()

    def _policy_path(self, scope: str) -> str:
        kind, _, name = scope.partition("/")
        if scope == "gateway/global":
            return "/policies/policy"
        if kind == "api":
            return f"/apis/{name}/policies/policy"
        if kind == "product":
            return f"/products/{name}/policies/policy"
        if kind == "operation":
            api, _, operation = name.partition(":")
            return f"/apis/{api}/operations/{operation}/policies/policy"
        raise NotOnAzure(f"policy scope {scope}")

    def _put_policy(self, path: str, xml: str) -> None:
        self.arm.put(path, {"properties": {"format": "rawxml", "value": rewrite_hosts(xml)}})
        self._wrote()

    def _manage(self, method: str, target: str, body) -> httpx.Response:
        parts = urlsplit(target)
        segments = parts.path.strip("/").split("/")
        kind = "/".join(segments[:1] + segments[2:3]) if segments[0] == "apis" else segments[0]
        handler = getattr(self, "_" + kind.replace("-", "_").replace("/", "_"), None)
        if handler is None:
            raise NotOnAzure(f"{method} {parts.path}")
        return handler(method, segments, body or {}, dict(parse_qsl(parts.query)))

    def _policies(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        scope = "/".join(segments[1:])
        if query.get("effective"):
            raise NotOnAzure("effective policy view")
        if method == "GET":
            found = self.arm.get(self._policy_path(scope), params={"format": "rawxml"})
            return _response(200, {"xml": found["properties"]["value"]})
        self._put_policy(self._policy_path(scope), body["xml"])
        return _response(200, {"xml": body["xml"]})

    def _apis(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        api = segments[1]
        if method == "DELETE":
            self.arm.delete(f"/apis/{api}", params={"deleteRevisions": "true"})
            self._wrote()
            return _response(200, {})
        properties = {
            "displayName": body.get("name") or api,
            "path": body["path"],
            "protocols": ["https"],
            "subscriptionRequired": body.get("subscription_required", True),
            "serviceUrl": rewrite_hosts(body["upstream_base_url"]),
        }
        self.arm.put(f"/apis/{api}", {"properties": properties})
        self.created.append(f"/apis/{api}")
        if body.get("policies_xml"):
            self._put_policy(f"/apis/{api}/policies/policy", body["policies_xml"])
        for product in body.get("products") or []:
            self.arm.put(f"/products/{product}/apis/{api}", {})
        self._wrote()
        return _response(200, {"id": api})

    def _apis_operations(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        api, operation = segments[1], segments[3]
        template = body["url_template"]
        properties = {
            "displayName": body.get("name") or operation,
            "method": body.get("method", "GET"),
            "urlTemplate": template,
            "templateParameters": [
                {"name": name, "type": "string", "required": True}
                for name in re.findall(r"\{(\w+)\}", template.split("?")[0])
            ],
        }
        self.arm.put(f"/apis/{api}/operations/{operation}", {"properties": properties})
        self._wrote()
        return _response(200, {"id": operation})

    def _apis_graphql(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        api = segments[1]
        current = self.arm.get(f"/apis/{api}")["properties"]
        kept = {key: current.get(key) for key in ("displayName", "path", "subscriptionRequired", "serviceUrl")}
        self.arm.put(f"/apis/{api}", {"properties": {**kept, "protocols": ["https"], "type": "graphql"}})
        document = {"contentType": GRAPHQL_SCHEMA_TYPE, "document": {"value": body["schema_document"]}}
        self.arm.put(f"/apis/{api}/schemas/graphql", {"properties": document})
        self._wrote()
        return _response(200, {})

    def _apis_resolvers(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        api, resolver = segments[1], segments[3]
        properties = {"displayName": body.get("name") or resolver, "path": f"{body['type_name']}/{body['field_name']}"}
        self.arm.put(f"/apis/{api}/resolvers/{resolver}", {"properties": properties})
        self._put_policy(f"/apis/{api}/resolvers/{resolver}/policies/policy", body["policies_xml"])
        return _response(200, {})

    def _products(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        product = segments[1]
        if method == "DELETE":
            self.arm.delete(f"/products/{product}", params={"deleteSubscriptions": "true"})
            return _response(200, {})
        properties = {
            "displayName": body.get("name") or product,
            "state": body.get("state", "published"),
            "subscriptionRequired": body.get("require_subscription", True),
        }
        self.arm.put(f"/products/{product}", {"properties": properties})
        self.created.append(f"/products/{product}")
        self._wrote()
        return _response(200, {"id": product})

    def _subscriptions(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        if method == "DELETE":
            self.arm.delete(f"/subscriptions/{segments[1]}")
            return _response(200, {})
        subscription = body["id"]
        properties = {
            "displayName": body.get("name") or subscription,
            "scope": "/apis" if body.get("all_apis") else f"/products/{body['products'][0]}",
            "state": body.get("state", "active"),
            **({"ownerId": "/users/" + body["owner_id"]} if body.get("owner_id") else {}),
            "primaryKey": body["primary_key"],
            "secondaryKey": body.get("secondary_key") or secrets.token_hex(16),
        }
        self.arm.put(f"/subscriptions/{subscription}", {"properties": properties})
        self.created.append(f"/subscriptions/{subscription}")
        self._wrote()
        return _response(200, {"id": subscription})

    def _users(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        user = segments[1]
        properties = {"email": body["email"], "firstName": body["first_name"], "lastName": body["last_name"]}
        self.arm.put(f"/users/{user}", {"properties": properties})
        self.created.append(f"/users/{user}")
        return _response(200, {"id": user})

    def _named_values(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        if len(segments) == 1:
            return _response(200, self.arm.get("/namedValues"))
        name = segments[1]
        if method == "GET":
            return _response(200, self.arm.get(f"/namedValues/{name}"))
        if "value_from_key_vault" in body:
            raise NotOnAzure("named value from a Key Vault this run does not create")
        existing = self.arm.call("GET", f"/namedValues/{name}", ok=(404,))
        current = existing.json()["properties"] if existing.status_code == 200 else {}
        if current.get("secret") and "value" not in body:
            current["value"] = self.arm.post(f"/namedValues/{name}/listValue")["value"]
        merged = {
            "displayName": body.get("display_name") or current.get("displayName") or name,
            "value": body.get("value", current.get("value")),
            "secret": body.get("secret", current.get("secret", False)),
        }
        self.arm.put(f"/namedValues/{name}", {"properties": merged})
        self.created.append(f"/namedValues/{name}")
        self._wrote()
        return _response(200, {"id": name})

    def _policy_fragments(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        name = segments[1]
        if method == "DELETE":
            self.arm.call("DELETE", f"/policyFragments/{name}")
            return _response(200, {})
        xml = body["xml"]
        if not xml.lstrip().startswith("<fragment"):
            xml = f"<fragment>{xml}</fragment>"
        self.arm.put(f"/policyFragments/{name}", {"properties": {"format": "rawxml", "value": rewrite_hosts(xml)}})
        self.created.append(f"/policyFragments/{name}")
        self._wrote()
        return _response(200, {"id": name})

    def _gateways(self, method: str, segments: list[str], body: dict, query: dict) -> httpx.Response:
        if segments[1:] == ["managed", "listDebugCredentials"]:
            api_id = os.environ["AZURE_APIM_SERVICE_ID"].rstrip("/") + "/apis/" + body["apiId"]
            request = {"credentialsExpireAfter": "PT1H", "apiId": api_id, "purposes": ["tracing"]}
            issued = self.arm.post("/gateways/managed/listDebugCredentials", request, version=DEBUG_API_VERSION)
            return _response(200, {"token": issued["token"]})
        if segments[1:] == ["managed", "listTrace"]:
            request = {"traceId": body["traceId"]}
            return _response(200, self.arm.post("/gateways/managed/listTrace", request, version=DEBUG_API_VERSION))
        raise NotOnAzure(f"{method} {'/'.join(segments)}")

    def cleanup(self) -> list[str]:
        problems = []
        order = ["/subscriptions/", "/apis/", "/products/", "/policyFragments/", "/namedValues/", "/users/"]
        for prefix in order:
            for resource in dict.fromkeys(r for r in self.created if r.startswith(prefix)):
                params = (
                    {"deleteRevisions": "true"}
                    if prefix == "/apis/"
                    else ({"deleteSubscriptions": "true"} if prefix in {"/products/", "/users/"} else {})
                )
                try:
                    self.arm.delete(resource, params=params)
                except RuntimeError as error:
                    problems.append(f"{resource}: {str(error)[:200]}")
        return problems
