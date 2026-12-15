import assert from "node:assert/strict";
import test from "node:test";
import { axisTicks, colourSlots, filterLogs, formatBytes, formatValue, lineRuns } from "../../app/console/monitoring-view.js";

test("an axis ends on a round number and marks few counts whole", () => {
  assert.deepEqual(axisTicks(0), [0, 1]);
  assert.deepEqual(axisTicks(3), [0, 1, 2, 3, 4]);
  assert.deepEqual(axisTicks(73), [0, 20, 40, 60, 80]);
  assert.deepEqual(axisTicks(100), [0, 25, 50, 75, 100]);
});

test("a line is broken where there were no calls", () => {
  assert.deepEqual(lineRuns([null, 1, 2, null, 0]), [
    [
      { index: 1, value: 1 },
      { index: 2, value: 2 },
    ],
    [{ index: 4, value: 0 }],
  ]);
  assert.deepEqual(lineRuns([null]), []);
});

test("a series keeps its colour when others arrive and leave", () => {
  const first = colourSlots(["b", "c"], new Map());
  const second = colourSlots(["a", "c"], first);
  assert.deepEqual([...second], [["c", 1], ["a", 0]]);
});

test("log filters match any column, or the start of a named one", () => {
  const ok = { Method: "GET", ApiId: "shop", ResponseCode: 200, LastErrorReason: null };
  const refused = { Method: "GET", ApiId: "orders", ResponseCode: 429, LastErrorReason: "RateLimitExceeded" };
  const find = (filter) => filterLogs([ok, refused], filter);
  assert.deepEqual(find(""), [ok, refused]);
  assert.deepEqual(find("SHOP"), [ok]);
  assert.deepEqual(find("responsecode:4xx"), [refused]);
  assert.deepEqual(find("LastErrorReason:rate"), [refused]);
  assert.deepEqual(find("ResponseCode:2"), [ok]);
  assert.deepEqual(find("get ApiId:orders ResponseCode:200"), []);
  // Not a column, so looked for as it is.
  assert.deepEqual(find("nope:x"), []);
  assert.deepEqual(find("null"), []);
});

test("values are shown with their unit", () => {
  assert.equal(formatValue(null, "MilliSeconds"), "—");
  assert.equal(formatValue(1.234, "MilliSeconds"), "1.23 ms");
  assert.equal(formatValue(12, "Count"), "12");
  assert.equal(formatBytes(2048), "2.0 KB");
});
