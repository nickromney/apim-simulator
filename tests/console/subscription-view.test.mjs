import assert from "node:assert/strict";
import test from "node:test";

import { decisionsFor, scopeText, stateClass, stateMark } from "../../app/console/subscription-view.js";

test("every state has a symbol and a sentence, so it reads without colour", () => {
  for (const state of ["active", "submitted", "rejected", "suspended", "cancelled", "expired", "unheard-of"]) {
    const mark = stateMark(state);
    assert.ok(mark.symbol, state);
    assert.ok(mark.meaning.length > 10, state);
  }
  assert.notEqual(stateMark("active").symbol, stateMark("submitted").symbol);
  assert.notEqual(stateMark("submitted").symbol, stateMark("rejected").symbol);
});

test("only an active subscription is tinted as working", () => {
  assert.equal(stateClass("active"), "ok");
  assert.equal(stateClass("submitted"), "client-error");
  assert.equal(stateClass("rejected"), "server-error");
  assert.equal(stateClass("suspended"), "server-error");
});

test("the scope says what the keys open", () => {
  assert.equal(scopeText({ products: ["starter"] }), "Product: starter");
  assert.equal(scopeText({ products: ["starter", "pro"] }), "Products: starter, pro");
  assert.equal(scopeText({ products: [], api_id: "orders" }), "API: orders");
  assert.equal(scopeText({ products: [], api_id: null, all_apis: true }), "All APIs");
  assert.equal(scopeText({ products: [], service_scoped: true }), "All APIs");
  assert.equal(scopeText({ products: [] }), "Nothing");
});

test("only a submitted subscription can be approved or rejected", () => {
  assert.deepEqual(decisionsFor("submitted").map((decision) => [decision.label, decision.state]), [
    ["Approve", "active"],
    ["Reject", "rejected"],
  ]);
  for (const state of ["active", "rejected", "suspended", "cancelled", "expired"]) assert.deepEqual(decisionsFor(state), []);
});
