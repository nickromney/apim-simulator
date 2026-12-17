from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import ApiConfig, GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.graphql_resolvers import GraphQLApiConfig, GraphQLResolverConfig
from app.main import create_app

FIXTURES = Path("tests/fixtures/policy_guides/configure-graphql-resolver")
SCHEMA = """type Query { getComment(id: ID!): Comment, getBlog(id: ID!): Blog, ping: String }
type Comment { id: ID!, text: String }
type Blog { id: ID!, title: String, comments: [Comment] }"""
KEY = OPERATOR


def _resolver(type_name, field, fixture=None, url="http://data.local/ping", extra=""):
    xml = (
        (FIXTURES / fixture).read_text()
        if fixture
        else f"<http-data-source><http-request><set-method>GET</set-method><set-url>{url}</set-url>{extra}</http-request></http-data-source>"
    )
    return GraphQLResolverConfig(
        name=field, type_name=type_name, field_name=field, description=f"Resolves {field}", policies_xml=xml
    )


def _client(resolvers=None):
    calls = []

    def upstream(req):
        calls.append(req)
        if req.url.path == "/api/comment/7":
            return httpx.Response(200, json={"id": "7", "text": "comment", "private": "omitted"})
        if req.url.path == "/api/blog/2":
            return httpx.Response(200, json=[{"id": "7", "text": "comment"}])
        if req.url.path == "/blog/2":
            return httpx.Response(200, json={"id": "2", "title": "blog"})
        return httpx.Response(200, text="pong")

    cfg = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "gql": ApiConfig(
                subscription_required=False,
                name="GraphQL",
                path="graphql",
                upstream_base_url="http://unused",
                graphql=GraphQLApiConfig(schema_document=SCHEMA, resolvers=resolvers or {}),
                policies_xml='<policies><inbound><set-header name="api-only"><value>once</value></set-header><base /></inbound><backend><base /></backend><outbound><set-header name="api-out"><value>once</value></set-header><base /></outbound></policies>',
            )
        },
    )
    from app.config import OperationConfig

    cfg.apis["gql"].operations = {"graphql": OperationConfig(name="GraphQL", method="POST", url_template="/")}
    return TestClient(
        create_app(config=cfg, http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    ), calls


def test_documented_arguments_variables_parent_and_schema_projection():
    resolvers = {
        "comment": _resolver("Query", "getComment", "example-06.xml"),
        "blog": _resolver("Query", "getBlog", url='@($"http://data.local/blog/{context.GraphQL.Arguments["id"]}")'),
        "comments": _resolver("Blog", "comments", "example-03.xml"),
    }
    client, calls = _client(resolvers)
    with client:
        response = client.post(
            "/graphql",
            json={
                "query": 'query($id: ID!){ getComment(id:$id){id text} getBlog(id:"2"){title comments{text}} }',
                "variables": {"id": "7"},
            },
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "data": {
            "getComment": {"id": "7", "text": "comment"},
            "getBlog": {"title": "blog", "comments": [{"text": "comment"}]},
        }
    }
    assert len(calls) == 3
    assert all(req.url.host != "unused" for req in calls)
    assert response.headers["api-out"] == "once"


def test_literal_arguments_raw_string_and_invalid_query():
    client, calls = _client(
        {"comment": _resolver("Query", "getComment", "example-06.xml"), "ping": _resolver("Query", "ping")}
    )
    with client:
        assert client.post("/graphql", json={"query": '{getComment(id:"7"){text} ping}'}).json() == {
            "data": {"getComment": {"text": "comment"}, "ping": "pong"}
        }
        invalid = client.post("/graphql", json={"query": "{missing}"})
        assert invalid.status_code == 200
        assert "Cannot query field" in invalid.json()["errors"][0]["message"]
        no_fields = client.post("/graphql", json={"query": "{}"})
        assert no_fields.status_code == 200
        assert no_fields.json()["errors"]
    assert len(calls) == 2


def test_independent_resolver_request_and_response_policy():
    request = '<set-header name="field-only"><value>field</value></set-header><set-body>@(context.Request.Body.As&lt;string&gt;(preserveContent: true))</set-body>'
    resolver = _resolver("Query", "getComment", url="http://data.local/api/comment/7", extra=request)
    resolver.policies_xml = resolver.policies_xml.replace("<set-method>GET", "<set-method>POST").replace(
        "</http-data-source>",
        '<http-response><set-body>{"id":"8","text":"transformed"}</set-body></http-response></http-data-source>',
    )
    client, calls = _client({"comment": resolver, "ping": _resolver("Query", "ping")})
    with client:
        response = client.post("/graphql", json={"query": '{getComment(id:"7"){id text} ping}'})
    assert response.json() == {"data": {"getComment": {"id": "8", "text": "transformed"}, "ping": "pong"}}
    field = next(req for req in calls if req.url.path.endswith("/7"))
    assert json.loads(field.content)["arguments"] == {"id": "7"}
    assert field.headers["field-only"] == "field"
    assert field.headers["content-length"] == str(len(field.content))
    assert "content-length" not in next(req for req in calls if req.url.path == "/ping").headers
    assert "field-only" not in next(req for req in calls if req.url.path == "/ping").headers


def test_management_schema_resolver_update_clone_unlinked_delete_and_auth():
    client, calls = _client()
    body = _resolver("Query", "ping").model_dump()
    with client:
        assert client.put("/apim/management/apis/gql/graphql", json={"schema_document": SCHEMA}).status_code == 401
        # The service takes text it cannot read, and keeps the schema it has.
        unread = client.put("/apim/management/apis/gql/graphql", headers=KEY, json={"schema_document": "invalid"})
        assert (unread.status_code, unread.json()["schema_document"]) == (200, SCHEMA)
        assert (
            client.put("/apim/management/apis/gql/graphql", headers=KEY, json={"schema_document": SCHEMA}).status_code
            == 200
        )
        assert client.put("/apim/management/apis/gql/resolvers/ping", headers=KEY, json=body).status_code == 200
        refused = client.put("/apim/management/apis/gql/resolvers/again", headers=KEY, json=body)
        assert refused.status_code == 400
        assert "Resolver with the same Type and Field already exists in the current API." in refused.text
        unnamed = {**body, "field_name": "other", "description": None}
        refused = client.put("/apim/management/apis/gql/resolvers/other", headers=KEY, json=unnamed)
        assert refused.status_code == 400
        assert refused.json()["detail"] == "API GraphQL resolver description is required and cannot be null."
        clone = {**body, "name": "unlinked", "field_name": "missing"}
        assert client.put("/apim/management/apis/gql/resolvers/clone", headers=KEY, json=clone).status_code == 200
        listed = client.get("/apim/management/apis/gql/resolvers", headers=KEY).json()
        assert {row["id"]: row["linked"] for row in listed} == {"ping": True, "clone": False}
        assert client.post("/graphql", json={"query": "{ping}"}).json() == {"data": {"ping": "pong"}}
        assert client.delete("/apim/management/apis/gql/resolvers/ping", headers=KEY).status_code == 200
        assert client.post("/graphql", json={"query": "{ping}"}).json() == {
            "errors": [
                {
                    "message": "Could not resolve value for path Query/ping. Contact the api owner for more details.",
                    "path": ["ping"],
                }
            ],
            "data": {"ping": None},
        }
        assert client.delete("/apim/management/apis/gql/resolvers/clone", headers=KEY).status_code == 200
        # With no resolver left, the call goes to the API's service URL, as on a live gateway.
        assert client.post("/graphql", json={"query": "{ping}"}).text == "pong"
    assert [call.url.host for call in calls] == ["data.local", "unused"]


def test_a_resolvers_query_is_the_one_in_its_url():
    extra = '<set-header name="resolver-query"><value>@(context.Request.Url.Query["q"].Last())</value></set-header>'
    client, calls = _client(
        {"ping": _resolver("Query", "ping", url="http://data.local/ping?q=one&amp;q=two", extra=extra)}
    )
    with client:
        assert client.post("/graphql?original=unused", json={"query": "{ping}"}).json() == {"data": {"ping": "pong"}}
    assert calls[0].headers["resolver-query"] == "two"
    assert calls[0].url.params.get_list("q") == ["one", "two"]
    assert "original" not in calls[0].url.params
