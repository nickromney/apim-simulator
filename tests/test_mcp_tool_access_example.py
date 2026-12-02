"""Per-product MCP tool access in examples/mcp.

One MCP server sits behind two products. The `mcp` product sees every tool;
`mcp-math` includes the mcp-tool-access fragments, which hide the other tools
from tools/list and refuse a tools/call for them.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import load_config
from app.main import create_app

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "mcp"
ALL_TOOLS = {"Ocp-Apim-Subscription-Key": "mcp-demo-key"}
MATH_ONLY = {"Ocp-Apim-Subscription-Key": "mcp-math-demo-key"}
TOOLS = [
    {"name": "add_numbers", "description": "Add two integers.", "inputSchema": {"type": "object"}},
    {"name": "uppercase", "description": "Convert text to uppercase.", "inputSchema": {"type": "object"}},
]


class _McpServer:
    """A stand-in MCP server that records the JSON-RPC methods it was sent."""

    def __init__(self, *, list_as_event_stream: bool = False) -> None:
        self.list_as_event_stream = list_as_event_stream
        self.seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            self.seen.append(request.method)
            return httpx.Response(405)
        rpc = json.loads(request.content)
        self.seen.append(rpc["method"])
        if rpc["method"] == "tools/list":
            reply = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"tools": TOOLS}}
            if self.list_as_event_stream:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=f"event: message\ndata: {json.dumps(reply)}\n\n",
                )
            return httpx.Response(200, json=reply)
        if rpc["method"] == "tools/call":
            text = f"called {rpc['params']['name']}"
            result = {"content": [{"type": "text", "text": text}]}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc.get("id"), "result": {}})


def _client(monkeypatch: pytest.MonkeyPatch, server: _McpServer) -> TestClient:
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "http.json"))
    transport = httpx.MockTransport(server)
    return TestClient(create_app(config=load_config(), http_client=httpx.AsyncClient(transport=transport)))


def _rpc(method: str, request_id: int | str = 1, **params: object) -> dict[str, object]:
    message: dict[str, object] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params:
        message["params"] = params
    return message


def test_unrestricted_product_lists_and_calls_every_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _McpServer()
    with _client(monkeypatch, server) as client:
        listed = client.post("/mcp", headers=ALL_TOOLS, json=_rpc("tools/list"))
        called = client.post("/mcp", headers=ALL_TOOLS, json=_rpc("tools/call", 2, name="uppercase", arguments={}))

    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == ["add_numbers", "uppercase"]
    assert called.json()["result"]["content"][0]["text"] == "called uppercase"
    assert server.seen == ["tools/list", "tools/call"]


def test_restricted_product_lists_only_its_allowed_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _McpServer()
    with _client(monkeypatch, server) as client:
        listed = client.post("/mcp", headers=MATH_ONLY, json=_rpc("tools/list", "list-1"))

    assert listed.status_code == 200
    # The server's own description and schema survive; only the entry is dropped.
    assert listed.json() == {"jsonrpc": "2.0", "id": "list-1", "result": {"tools": [TOOLS[0]]}}
    assert server.seen == ["tools/list"]


def test_restricted_product_cannot_call_a_hidden_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _McpServer()
    with _client(monkeypatch, server) as client:
        hidden = client.post("/mcp", headers=MATH_ONLY, json=_rpc("tools/call", 7, name="uppercase", arguments={}))
        allowed = client.post("/mcp", headers=MATH_ONLY, json=_rpc("tools/call", 8, name="add_numbers", arguments={}))

    assert hidden.status_code == 200
    assert hidden.headers["content-type"].startswith("application/json")
    assert hidden.json() == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32601, "message": "Tool disabled by API Management policy: uppercase"},
    }
    assert allowed.json()["result"]["content"][0]["text"] == "called add_numbers"
    # The refused call never reached the MCP server.
    assert server.seen == ["tools/call"]


def test_restricted_product_passes_other_messages_through(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _McpServer()
    with _client(monkeypatch, server) as client:
        initialize = client.post("/mcp", headers=MATH_ONLY, json=_rpc("initialize", 1, protocolVersion="2025-06-18"))
        notification = client.post(
            "/mcp", headers=MATH_ONLY, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        stream = client.get("/mcp", headers=MATH_ONLY)

    assert initialize.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert notification.status_code == 200
    assert stream.status_code == 405
    assert server.seen == ["initialize", "notifications/initialized", "GET"]


def test_restricted_product_refuses_a_tool_list_it_cannot_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _McpServer(list_as_event_stream=True)
    with _client(monkeypatch, server) as client:
        listed = client.post("/mcp", headers=MATH_ONLY, json=_rpc("tools/list", 3))

    assert listed.status_code == 200
    assert listed.json() == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {"code": -32603, "message": "Tool list could not be filtered by API Management policy"},
    }
    assert "uppercase" not in listed.text


TOOLS_FROM_TOKEN = """
<policies>
  <inbound>
    <base />
    <validate-jwt header-name="Authorization" require-scheme="Bearer" require-expiration-time="false" output-token-variable-name="jwt">
      <issuer-signing-keys><key>c2VjcmV0LXNlY3JldC1zZWNyZXQtc2VjcmV0LXNlY3JldA==</key></issuer-signing-keys>
    </validate-jwt>
    <set-variable name="mcp-allowed-tools" value="@(((Jwt)context.Variables[&quot;jwt&quot;]).Claims.GetValueOrDefault(&quot;tools&quot;, &quot;&quot;))" />
    <include-fragment fragment-id="mcp-tool-access-inbound" />
  </inbound>
  <backend><base /></backend>
  <outbound>
    <base />
    <include-fragment fragment-id="mcp-tool-access-outbound" />
  </outbound>
  <on-error><base /></on-error>
</policies>
"""


def _bearer(**claims: object) -> dict[str, str]:
    token = jwt.encode(claims, b"secret-secret-secret-secret-secret", algorithm="HS256")
    return {**ALL_TOOLS, "Authorization": f"Bearer {token}"}


def test_allowed_tools_can_come_from_a_token_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same fragments decide by caller identity when a claim supplies the list."""
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "http.json"))
    config = load_config()
    config.products["mcp"].policies_xml = TOOLS_FROM_TOKEN
    server = _McpServer()
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    one_tool = _bearer(sub="analyst", tools=["add_numbers"])
    both_tools = _bearer(sub="admin", tools=["add_numbers", "uppercase"])
    call_uppercase = _rpc("tools/call", 5, name="uppercase", arguments={})

    with TestClient(app) as client:
        no_token = client.post("/mcp", headers=ALL_TOOLS, json=_rpc("tools/list"))
        analyst_list = client.post("/mcp", headers=one_tool, json=_rpc("tools/list"))
        analyst_call = client.post("/mcp", headers=one_tool, json=call_uppercase)
        admin_list = client.post("/mcp", headers=both_tools, json=_rpc("tools/list"))
        admin_call = client.post("/mcp", headers=both_tools, json=call_uppercase)

    assert no_token.status_code == 401
    assert [tool["name"] for tool in analyst_list.json()["result"]["tools"]] == ["add_numbers"]
    assert analyst_call.json()["error"]["code"] == -32601
    assert [tool["name"] for tool in admin_list.json()["result"]["tools"]] == ["add_numbers", "uppercase"]
    assert admin_call.json()["result"]["content"][0]["text"] == "called uppercase"
    assert server.seen == ["tools/list", "tools/list", "tools/call"]
