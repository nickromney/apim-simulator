import assert from "node:assert/strict";
import test from "node:test";

import {
  apiBody, apiDraft, asSentence, deleteApiQuestion, importBody, importFormatFor, importSummary, formatMockBody, mockChoices, mockRequest, takenProblem,
  operationBody, operationDraft, versionRequest, versionSetText,
} from "../../app/console/authoring-view.js";

test("an API save keeps what the form does not show, and its policy", () => {
  const stored = { id: "a", name: "A", path: "a", upstream_base_url: "http://b.test", products: ["p"], protocols: ["https"] };
  const draft = { ...apiDraft(stored), name: "", path: "new" };
  assert.equal(draft.upstream_path_prefix, "");
  assert.equal(draft.translate_required_query_parameters, "template");
  const body = apiBody(draft, stored, "<policies />");
  assert.deepEqual(body.products, ["p"]);
  assert.deepEqual(body.protocols, ["https"]);
  assert.equal(body.name, "a", "a blank display name falls back to the ID");
  assert.equal(body.path, "new");
  assert.equal(body.policies_xml, "<policies />");
  assert.equal(apiBody(draft).policies_xml, "");
});

test("an operation save keeps its metadata and sends a blank description as null", () => {
  const stored = { id: "get", name: "Get", method: "GET", url_template: "/", description: null, responses: [{ status_code: 200 }] };
  const body = operationBody({ ...operationDraft(stored), method: "POST" }, stored, "<policies />");
  assert.equal(body.method, "POST");
  assert.equal(body.description, null);
  assert.deepEqual(body.responses, [{ status_code: 200 }]);
});

test("a specification file is imported by its extension, and the import says what it did", () => {
  assert.equal(importFormatFor("Spec.JSON"), "openapi+json");
  assert.equal(importFormatFor("spec.yaml"), "openapi");
  const body = importBody({ id: "a", name: "", path: "a", translate_required_query_parameters: "query" },
    { format: "openapi", value: "  openapi: 3.0.0 ", upstream: " " });
  assert.equal(body.name, "a");
  assert.equal(body.content_value, "openapi: 3.0.0");
  assert.equal(body.upstream_base_url, undefined);
  assert.equal(body.translate_required_query_parameters, "query");
  assert.equal(importSummary({ import: { operation_count: 3, diagnostics: [] } }), "3 operations");
  assert.equal(importSummary({ import: { operation_count: 1, diagnostics: ["Skipped x.", "Skipped y."] } }), "1 operation · Skipped x. Skipped y.");
});

const operation = {
  responses: [
    { status_code: 200, representations: [
      { content_type: "application/json", examples: [{ name: "none", value: null }, { name: "ok", value: { a: 1 } }, { name: "later", value: 2 }] },
      { content_type: "text/plain", examples: [{ name: "text", value: "hello" }] },
    ] },
    { status_code: "default", representations: [{ content_type: "application/json", examples: [{ name: "d", value: 1 }] }] },
    { status_code: 404 },
  ],
};

test("mocking offers the first non-null example of each numbered status and content type", () => {
  const choices = mockChoices(operation);
  assert.deepEqual(choices.map((item) => [item.status, item.contentType, item.name]), [
    [200, "application/json", "ok"],
    [200, "text/plain", "text"],
  ]);
  assert.equal(formatMockBody(choices[0]), '{\n  "a": 1\n}');
  assert.equal(formatMockBody(choices[1]), "hello");
  assert.deepEqual(mockChoices({}), []);
});

test("a response example is checked before it is sent", () => {
  const form = { status: "200", contentType: "application/json", body: '{"a": 2}', dirty: true };
  const [ok] = mockChoices(operation);
  assert.deepEqual(mockRequest("response", form, ok), {
    path: "response-example",
    body: { status_code: 200, content_type: "application/json", example_name: "ok", value: { a: 2 } },
  });
  assert.equal(mockRequest("response", form, null).body.example_name, null);
  assert.match(mockRequest("response", { ...form, status: "99" }, null).problem, /100 to 599/);
  assert.match(mockRequest("response", { ...form, contentType: " " }, null).problem, /content type/);
  assert.match(mockRequest("response", { ...form, body: "{" }, null).problem, /valid JSON/);
  assert.match(mockRequest("response", { ...form, body: "null" }, null).problem, /non-null/);
  assert.match(mockRequest("response", { ...form, status: "201" }, ok).problem, /create a new response example/);
  assert.equal(mockRequest("response", { ...form, contentType: "text/plain", body: "{" }, null).body.value, "{");
});

test("mocking is switched only when the example is saved", () => {
  const form = { status: "200", contentType: "application/json", body: "{}", dirty: false };
  assert.deepEqual(mockRequest("enable", form, null), {
    path: "mock-response", body: { enabled: true, status_code: 200, content_type: "application/json" },
  });
  assert.equal(mockRequest("disable", { ...form, status: "" }, null).body.enabled, false);
  assert.match(mockRequest("enable", { ...form, dirty: true }, null).problem, /Save the response example/);
});

test("a version needs its fields, and a new version set its scheme", () => {
  const form = { versionId: " orders-v2 ", label: "v2", setId: "", newSetId: "orders", scheme: "Header", selector: " Api-Version " };
  assert.deepEqual(versionRequest(form, []).body, {
    version_id: "orders-v2", api_version: "v2", version_set_id: "orders", versioning_scheme: "Header", version_header_name: "Api-Version",
  });
  assert.equal(versionRequest({ ...form, scheme: "Query" }, []).body.version_query_name, "Api-Version");
  assert.deepEqual(versionRequest({ ...form, scheme: "Path", selector: "" }, []).body.versioning_scheme, "Path");
  assert.match(versionRequest({ ...form, selector: "" }, []).problem, /required/);
  assert.match(versionRequest({ ...form, label: "" }, []).problem, /required/);
  assert.match(versionRequest(form, [{ id: "orders" }]).problem, /already exists/);
  assert.deepEqual(versionRequest({ ...form, setId: "existing" }, [{ id: "existing" }]).body, {
    version_id: "orders-v2", api_version: "v2", version_set_id: "existing",
  });
});

test("an existing version set says how it finds the version", () => {
  assert.equal(versionSetText({ versioning_scheme: "Segment" }), "Scheme: Path");
  assert.equal(versionSetText({ versioning_scheme: "Header", version_header_name: "Api-Version" }), "Scheme: Header (Api-Version)");
  assert.equal(versionSetText({ versioning_scheme: "Query", version_query_name: "v" }), "Scheme: Query (v)");
});

test("the delete question names the API and counts its operations", () => {
  assert.equal(deleteApiQuestion({ id: "orders", operations: [] }), "Delete API orders?");
  assert.equal(deleteApiQuestion({ id: "orders", operations: [{}] }), "Delete API orders and its operation?");
  assert.equal(deleteApiQuestion({ id: "orders", operations: [{}, {}, {}] }), "Delete API orders and its 3 operations?");
});

test("an import keeps the API's path prefix, which a document cannot hold", () => {
  const api = { id: "pets", name: "Pets", path: "pets", upstream_path_prefix: "/pet" };
  const body = importBody(api, { format: "openapi", value: "x", upstream: "http://pets.test" });
  assert.equal(body.upstream_path_prefix, "/pet");
  assert.equal(body.upstream_base_url, "http://pets.test");
});

test("a new resource cannot take an ID in use, whatever its case", () => {
  assert.equal(takenProblem("an API", " PETS ", [{ id: "pets" }]), "There is already an API with the ID pets. Choose another ID.");
  assert.equal(takenProblem("a release", "r2", [{ id: "r1" }]), "");
});

test("a reason from the gateway ends as a sentence", () => {
  assert.equal(asSentence("requires JSON content"), "requires JSON content.");
  assert.equal(asSentence("Not found. "), "Not found.");
});
