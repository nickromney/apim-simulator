import assert from "node:assert/strict";
import test from "node:test";
import { areaFromHash, draftFor, firstCall, menu, resources, saveBody } from "../src/areas.ts";

test("the menu is grouped and ordered as Azure's is", () => {
  assert.deepEqual(
    menu.map(({ group, items }) => [group, items.map((item) => item.label)]),
    [
      ["", ["Overview"]],
      [
        "APIs",
        [
          "Workspaces",
          "APIs",
          "Products",
          "Subscriptions",
          "Named values",
          "Backends",
          "Policy fragments",
          "API tags",
          "Schemas",
        ],
      ],
      ["Developer portal", ["Users", "Groups"]],
      ["Monitoring", ["Analytics", "Metrics", "Logs", "Request traces"]],
    ],
  );
});

test("an address opens its page, and an unknown one opens the overview", () => {
  assert.equal(areaFromHash("#named-values"), "named-values");
  assert.equal(areaFromHash("#nope"), "overview");
  assert.equal(areaFromHash(""), "overview");
});

test("saving keeps what the form does not show", () => {
  const item = { id: "b", url: "https://a.test", description: "x", circuit_breaker: { failures: 3 } };
  const draft = { ...draftFor(resources.backends, item), description: "" };
  assert.deepEqual(saveBody(resources.backends, draft, item), { ...item, description: null });
});

test("a fragment is saved without the workspace its GET reports", () => {
  const item = { id: "f", xml: "<fragment />", workspace: "w" };
  assert.deepEqual(saveBody(resources["policy-fragments"], draftFor(resources["policy-fragments"], item), item), {
    id: "f",
    xml: "<fragment />",
  });
});

test("a first call is one that needs no key", () => {
  const post = { method: "POST" };
  const get = { method: "GET" };
  const keyed = { products: ["paid"], operations: [get] };
  const open = { products: ["free"], operations: [post, get] };
  const products = [
    { id: "paid", require_subscription: true },
    { id: "free", require_subscription: false },
  ];
  assert.deepEqual(firstCall([keyed, open], products), { api: open, operation: get });
  assert.deepEqual(firstCall([keyed], products), { api: keyed, operation: get });
  assert.equal(firstCall([{ products: [], operations: [] }], products), null);
});
