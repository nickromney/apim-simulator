import assert from "node:assert/strict";
import test from "node:test";
import {
  answerKind,
  elapsedMs,
  formatMs,
  reasonText,
  relativeTime,
  resendRequest,
  statusClass,
  statusMark,
  stepMessage,
  timelineSections,
  timelineSpan,
} from "../../app/console/trace-view.js";

test("a status is classed by its hundred", () => {
  assert.deepEqual([200, 304, 401, 404, 500].map(statusClass), [
    "ok",
    "redirect",
    "client-error",
    "client-error",
    "server-error",
  ]);
});

test("a known reason is worded, an unknown one is shown as recorded", () => {
  assert.equal(reasonText("missing_subscription"), "No subscription key was sent");
  assert.equal(reasonText("some_new_reason"), "some new reason");
  assert.equal(reasonText(null), "");
});

test("relative time counts back from the moment the list was read", () => {
  const now = Date.parse("2026-12-06T12:00:00Z");
  assert.equal(relativeTime("2026-12-06T11:59:58Z", now), "just now");
  assert.equal(relativeTime("2026-12-06T11:59:30Z", now), "30s ago");
  assert.equal(relativeTime("2026-12-06T11:50:00Z", now), "10m ago");
});

test("an APIM elapsed span becomes milliseconds", () => {
  assert.equal(elapsedMs("00:00:00.0012349")?.toFixed(4), "1.2349");
  assert.equal(elapsedMs("00:01:02.5"), 62500);
  assert.equal(elapsedMs(undefined), null);
  assert.equal(formatMs(1.2349), "1.23 ms");
  assert.equal(formatMs(250.4), "250 ms");
});

test("a step is summarised from its own message and what it changed", () => {
  assert.equal(
    stepMessage("set-header", {
      message: "Specified value was assigned to the header (see below).",
      header: { name: "x-env", value: "dev" },
    }),
    "Specified value was assigned to the header: x-env = dev",
  );
  assert.equal(
    stepMessage("set-variable", { message: "Context variable was successfully set.", name: "who", value: "anon" }),
    "Context variable was successfully set: who = anon",
  );
  assert.equal(
    stepMessage("forward-request", { response: { status: { code: 200, reason: "OK" } } }),
    "Backend answered 200 OK",
  );
  assert.equal(stepMessage("graphql-configuration-setup", "Skipping GraphQL"), "Skipping GraphQL");
});

test("entries are grouped under the sections a request passes through, in that order", () => {
  const sections = timelineSections([
    { section: "outbound", source: "set-header", elapsed: "00:00:00.0140000", data: { message: "done" } },
    { section: "inbound", source: "set-header", elapsed: "00:00:00.0000785", data: { message: "first" } },
    { section: "backend", source: "forward-request", elapsed: "00:00:00.0016935", data: {} },
  ]);
  assert.deepEqual(
    sections.map((group) => [group.label, group.steps.map((step) => step.message)]),
    [
      ["Inbound", ["first"]],
      ["Backend", ["forward-request"]],
      ["Outbound", ["done"]],
    ],
  );
  assert.equal(timelineSpan(sections), 14);
});

test("a status says what it means without colour", () => {
  assert.equal(new Set([200, 304, 404, 500].map((status) => statusMark(status).symbol)).size, 4);
  for (const status of [404, 500]) assert.match(statusMark(status).meaning, /^Error/);
  assert.equal(statusMark(200).meaning, "Success");
});

test("only an answer that succeeded is shown as a success", () => {
  assert.deepEqual([200, 304, 401, 503].map(answerKind), ["ok", "ok", "", ""]);
});

test("a traced call is sent again with its query and headers, less those the sender sets", () => {
  const item = { method: "GET", path: "/api/echo" };
  const entries = [
    {
      section: "inbound",
      source: "api-inspector",
      data: {
        request: {
          method: "GET",
          url: "http://localhost:8000/api/echo?x=1",
          headers: [
            { name: "Host", value: "localhost:8000" },
            { name: "Ocp-Apim-Subscription-Key", value: "key" },
            { name: "Apim-Debug-Authorization", value: "token" },
          ],
        },
      },
    },
  ];
  assert.deepEqual(resendRequest(item, entries), {
    request: { method: "GET", path: "/api/echo?x=1", headers: { "Ocp-Apim-Subscription-Key": "key" } },
    complete: true,
  });
  assert.deepEqual(resendRequest(item, []), {
    request: { method: "GET", path: "/api/echo", headers: {} },
    complete: false,
  });
});
