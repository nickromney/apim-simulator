import assert from "node:assert/strict";
import test from "node:test";
import { scanPolicy } from "../../app/console/policy-xml.js";
import { filterRequests } from "../../app/console/request-filter.js";
import { bodySize, curlCommand, prettyJsonText, responseChanges, responseHint, sameRequest } from "../../app/console/response-view.js";

const response = (over = {}) => ({ status_code: 200, headers: {}, body_text: "", body_base64: null, ...over });

test("pretty JSON keeps numbers as they were sent and rejects other text", () => {
  assert.equal(
    prettyJsonText('{"id":12345678901234567890,"n":1.0,"a":[],"t":"x, {y}: \\""}'),
    '{\n  "id": 12345678901234567890,\n  "n": 1.0,\n  "a": [],\n  "t": "x, {y}: \\""\n}',
  );
  assert.equal(prettyJsonText("<xml/>"), null);
});

test("body size counts bytes, not characters", () => {
  assert.equal(bodySize(response({ body_text: "é" })), 2);
  assert.equal(bodySize(response({ body_text: null, body_base64: "AAE=" })), 2);
});

test("curl quotes values so the shell cannot read them", () => {
  assert.equal(
    curlCommand("http://localhost:8000/", {
      method: "POST",
      path: "/a",
      query: { q: "x y" },
      headers: { "X-A": "it's $HOME" },
      body_text: "{}",
    }),
    [
      "curl -i -X POST 'http://localhost:8000/a?q=x+y'",
      "-H 'X-A: it'\\''s $HOME'",
      "-H 'Content-Type:'",
      "--data-raw '{}'",
    ].join(" \\\n  "),
  );
  assert.equal(
    curlCommand("http://h", { method: "GET", path: "/a?b=1", query: { c: "2" } }),
    "curl -i 'http://h/a?b=1&c=2'",
  );
});

test("response changes ignore headers that differ on every call", () => {
  const before = response({ headers: { date: "1", "X-Old": "a", etag: "1" } });
  const after = response({ status_code: 401, headers: { date: "2", "x-new": "b", etag: "2" }, body_text: "no" });
  assert.deepEqual(responseChanges(before, after), [
    "Status changed from 200 OK to 401 Unauthorized",
    "Header added: x-new: b",
    "Header changed: etag: 1 → 2",
    "Header removed: x-old",
    "Body changed",
  ]);
  assert.deepEqual(responseChanges(before, { ...before, headers: { ...before.headers, date: "3" } }), []);
});

test("only identical requests are compared", () => {
  const request = { method: "GET", path: "/a", headers: { a: "1", b: "2" } };
  assert.ok(
    sameRequest(request, { method: "GET", path: "/a", headers: { b: "2", a: "1" }, query: {}, body_text: null }),
  );
  assert.ok(!sameRequest(request, { ...request, headers: { a: "1" } }));
});

test("request filter combines terms", () => {
  const item = (method, path, status_code, duration_ms, api_id) => ({ method, path, status_code, duration_ms, api_id });
  const items = [item("GET", "/api/echo", 200, 5, "default"), item("POST", "/demo/x", 401, 250, "demo")];
  const paths = (filter) => filterRequests(items, filter).map((row) => row.path);
  assert.deepEqual(paths("status:4xx"), ["/demo/x"]);
  assert.deepEqual(paths("status:error slow:>200"), ["/demo/x"]);
  assert.deepEqual(paths("slow:>300"), []);
  assert.deepEqual(paths("method:get ECHO"), ["/api/echo"]);
  assert.deepEqual(paths("api:demo"), ["/demo/x"]);
  assert.equal(paths("status:").length, 2);
});

test("policy scan reproduces its input and accepts unescaped expressions", () => {
  const xml = `<policies>
  <!-- a < b -->
  <inbound><base /><set-variable name="x" value="@(context.Request.Headers.GetValueOrDefault("a","<b>") != null && 1 < 2)" />
  <set-body>@{ return "</inbound>" + (1 < 2 ? "}" : "{"); }</set-body></inbound>
</policies>`;
  const { tokens, problem } = scanPolicy(xml);
  assert.equal(problem, null);
  assert.equal(tokens.map((token) => token.text).join(""), xml);
  assert.equal(tokens.filter((token) => token.kind === "expression").length, 2);
});

test("policy scan names the first mistake and its line", () => {
  assert.deepEqual(scanPolicy("<policies>\n<inbound>\n</policies>").problem, {
    line: 3,
    message: "</policies> closes <inbound>, which is still open",
  });
  assert.equal(scanPolicy("<policies>\n<inbound>").problem.message, "<inbound> is never closed");
  assert.equal(scanPolicy('<a x="1>\n<b/>').problem.line, 1);
  const broken = '<a <b x="';
  assert.equal(
    scanPolicy(broken)
      .tokens.map((token) => token.text)
      .join(""),
    broken,
  );
});

test("a refused key says what to do next", () => {
  const refused = (kind) => response({ status_code: 401, body_text: `Access denied due to ${kind} subscription key.` });
  assert.match(responseHint(refused("missing")), /Choose a saved key/);
  assert.match(responseHint(refused("invalid")), /does not open this API/);
  assert.equal(responseHint(response()), "");
});
