import assert from "node:assert/strict";
import test from "node:test";

import { filterRequests } from "../../app/console/request-filter.js";

const items = [
  { method: "GET", path: "/api/echo", status_code: 200, duration_ms: 12, api_id: "demo", route: "demo:echo", reason: "upstream_response" },
  { method: "POST", path: "/api/orders", status_code: 401, duration_ms: 3, api_id: "orders", route: null, reason: "missing_subscription" },
  { method: "GET", path: "/api/slow", status_code: 502, duration_ms: 950, api_id: "demo", route: "demo:slow", reason: "backend_response_failure" },
];
const paths = (filter) => filterRequests(items, filter).map((item) => item.path);

test("no filter keeps every request", () => {
  assert.equal(filterRequests(items, "  ").length, 3);
});

test("a word matches the path, method, route, reason or status", () => {
  assert.deepEqual(paths("echo"), ["/api/echo"]);
  assert.deepEqual(paths("missing_sub"), ["/api/orders"]);
  assert.deepEqual(paths("POST"), ["/api/orders"]);
});

test("status: takes a class, a prefix or 'error'", () => {
  assert.deepEqual(paths("status:4xx"), ["/api/orders"]);
  assert.deepEqual(paths("status:50"), ["/api/slow"]);
  assert.deepEqual(paths("status:error"), ["/api/orders", "/api/slow"]);
});

test("method:, api: and slow: narrow further, and every term must match", () => {
  assert.deepEqual(paths("method:get api:demo"), ["/api/echo", "/api/slow"]);
  assert.deepEqual(paths("method:get slow:>200"), ["/api/slow"]);
  assert.deepEqual(paths("api:demo status:2xx slow:100"), []);
});

test("a field still being typed does not empty the list", () => {
  assert.equal(filterRequests(items, "status:").length, 3);
  assert.equal(filterRequests(items, "slow:>").length, 3);
});
