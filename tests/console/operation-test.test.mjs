import assert from "node:assert/strict";
import test from "node:test";
import { fillOperationTestPath, operationTestParameters, operationTestPath } from "../../app/console/operation-test.js";

test("path fields use the template spelling and include undocumented placeholders", () => {
  const id = { name: "widgetid", type: "integer", required: true, default_value: "42" };
  const result = operationTestParameters({
    url_template: "/widgets/{widgetId}/files/{*tail}",
    template_parameters: [id],
  });
  assert.deepEqual(result.path, [
    { ...id, name: "widgetId" },
    { name: "tail", type: "string", required: true },
  ]);
  assert.deepEqual(result.query, []);
});

test("operation test paths preserve wildcard separators and normalize a root API", () => {
  const path = operationTestPath("/", "/widgets/{widgetId}/files/{*tail}?mode=full");
  assert.equal(
    fillOperationTestPath(path, { widgetId: "42", tail: "dir/file #1" }),
    "/widgets/42/files/dir/file%20%231",
  );
  assert.equal(operationTestPath("/", "/"), "/");
});

test("query fields use URL keys and preserve literal routing constraints", () => {
  const limit = { name: "pageSize", type: "integer", required: true, default_value: "25" };
  const result = operationTestParameters({
    url_template: "/widgets?mode=full%20detail&limit={pageSize}&empty=",
    template_parameters: [limit],
  });
  assert.deepEqual(result.query, [{ ...limit, name: "limit" }]);
  assert.deepEqual(result.literalQuery, { mode: "full detail", empty: "" });
});

const {
  apiMatches, firstCall, initialTestBody, initialTestForm, operationMatches, operationTestRequest, parameterValue, sampleSchema,
} = await import("../../app/console/operation-test.js");

const orders = {
  id: "orders",
  name: "Orders",
  path: "orders",
  products: ["starter"],
  schemas: [
    {
      id: "Order",
      content_type: "application/json",
      value: JSON.stringify({
        components: {
          schemas: {
            Order: { type: "object", properties: { id: { type: "integer" }, note: { type: "string", example: "hi" }, line: { $ref: "#/components/schemas/Line" } } },
            Line: { type: "object", properties: { sku: { enum: ["A", "B"] }, parent: { $ref: "#/components/schemas/Order" } } },
          },
        },
      }),
    },
  ],
  operations: [],
};
const create = {
  id: "create",
  name: "Create order",
  method: "POST",
  url_template: "/{id}?mode={mode}",
  template_parameters: [{ name: "id", type: "integer", required: true }],
  request: {
    query_parameters: [{ name: "mode", type: "string", values: ["fast", "slow"] }],
    headers: [{ name: "X-Tenant", type: "string", default_value: "acme" }],
    representations: [{ content_type: "application/json", schema_id: "Order" }],
  },
};

test("a sample body follows the schema and stops where it refers to itself", () => {
  assert.deepEqual(sampleSchema("Order", orders), { id: 0, note: "hi", line: { sku: "A", parent: {} } });
  assert.deepEqual(sampleSchema("Missing", orders), {});
  assert.deepEqual(sampleSchema("Order", { schemas: [{ id: "Order", value: "not json" }] }), {});
});

test("a parameter starts at its default, first allowed value, example or a value of its type", () => {
  assert.equal(parameterValue({ type: "string", default_value: "d", values: ["v"] }), "d");
  assert.equal(parameterValue({ type: "string", values: ["v"] }), "v");
  assert.equal(parameterValue({ type: "string", examples: [{ value: 7 }] }), "7");
  assert.equal(parameterValue({ type: "Integer" }), "1");
  assert.equal(parameterValue({ type: "boolean" }), "true");
  assert.equal(parameterValue({ type: "string" }), "value");
});

test("the body starts at the operation's example before its schema", () => {
  const withExample = { request: { representations: [{ schema_id: "Order", examples: [{ value: { id: 9 } }] }] } };
  assert.equal(initialTestBody(withExample, orders), '{\n  "id": 9\n}');
  assert.equal(initialTestBody({ request: { representations: [{ examples: [{ value: "raw" }] }] } }, orders), "raw");
  assert.equal(initialTestBody({}, orders), "");
});

test("the form starts filled in and asks for a trace", () => {
  const form = initialTestForm(create, orders);
  assert.deepEqual(form.pathParams, { id: "1" });
  assert.deepEqual(form.query, { mode: "fast" });
  assert.deepEqual(form.headers, { "x-apim-trace": "true", "X-Tenant": "acme" });
  assert.equal(JSON.parse(form.body).note, "hi");
});

test("the request carries the key under the names the operation reads", () => {
  const form = { ...initialTestForm(create, orders), subscriptionKey: "k" };
  const sent = operationTestRequest(orders, create, null, form);
  assert.equal(sent.method, "POST");
  assert.equal(sent.path, "/orders/1");
  assert.equal(sent.headers["Ocp-Apim-Subscription-Key"], "k");
  assert.equal(sent.headers["Content-Type"], "application/json");
  assert.deepEqual(sent.query, { mode: "fast" });

  const summary = { subscription_key_names: { header_names: ["X-Key"], query_param_names: ["key"] } };
  const named = operationTestRequest(orders, create, summary, form);
  assert.equal(named.headers["X-Key"], "k");
  assert.equal(named.query.key, "k");
  const own = operationTestRequest({ ...orders, subscription_header_names: ["X-Api"] }, create, summary, form);
  assert.equal(own.headers["X-Api"], "k");
  assert.equal("X-Key" in own.headers, false);

  const none = operationTestRequest(orders, create, summary, { ...form, subscriptionKey: "", body: "" });
  assert.equal("X-Key" in none.headers, false);
  assert.equal("Content-Type" in none.headers, false);
  assert.equal(none.body_text, undefined);
});

test("the request carries the version where the version set looks for it", () => {
  const form = initialTestForm(create, orders);
  const versioned = { ...orders, api_version_set: "set", api_version: "v2" };
  const send = (set) => operationTestRequest(versioned, create, { api_version_sets: [{ id: "set", ...set }] }, form);
  assert.equal(send({ versioning_scheme: "Header", version_header_name: "Api-Version" }).headers["Api-Version"], "v2");
  assert.equal(send({ versioning_scheme: "Query", version_query_name: "api-version" }).query["api-version"], "v2");
  assert.equal(send({ versioning_scheme: "Segment" }).path, "/orders/v2/1");
  assert.equal(operationTestRequest(versioned, create, { api_version_sets: [] }, form).path, "/orders/1");
});

test("the explorer's search finds an API by its operations, and narrows the operations", () => {
  const api = { ...orders, operations: [create, { id: "list", name: "List", method: "GET", url_template: "/" }] };
  assert.equal(apiMatches(api, ""), true);
  assert.equal(apiMatches(api, " CREATE "), true);
  assert.equal(apiMatches(api, "billing"), false);
  assert.equal(operationMatches(api, create, "post"), true);
  assert.equal(operationMatches(api, api.operations[1], "post"), false);
  assert.equal(operationMatches(api, api.operations[1], "orders"), true);
});

test("the first call suggested needs no key, and is a GET when there is one", () => {
  const get = { id: "g", method: "GET" };
  const post = { id: "p", method: "POST" };
  const closed = { id: "closed", products: ["paid"], operations: [get] };
  const open = { id: "open", products: ["free"], operations: [post, get] };
  const products = [{ id: "paid", require_subscription: true }, { id: "free", require_subscription: false }];
  assert.deepEqual(firstCall([closed, open], products), { api: open, operation: get });
  assert.equal(firstCall([{ id: "empty", products: [], operations: [] }], products), null);
  assert.equal(firstCall([closed], products).api, closed);
});
