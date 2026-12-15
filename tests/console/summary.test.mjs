import assert from "node:assert/strict";
import test from "node:test";

import { readSummary } from "../../app/console/summary.js";
import { policyScopes } from "../../app/console/policy-view.js";

const pets = { id: "pets", policy_scope: { scope_type: "api", scope_name: "pets" }, operations: [] };
const gateway = { scope_type: "gateway", scope_name: "gateway" };

/** Answers from a table of paths; a path that is not in it is refused with the status given. */
const gatewayOf = (answers, status = 403) => async (path) => {
  const name = path.replace("/apim/management/", "");
  if (name in answers) return answers[name];
  throw Object.assign(new Error(`refused ${name}`), { status });
};

test("a client that may read the summary gets it as it is", async () => {
  const summary = { apis: [pets] };
  assert.equal(await readSummary(gatewayOf({ summary })), summary);
});

test("a reader gets the lists it may read, and no subscriptions", async () => {
  const read = await readSummary(gatewayOf({ apis: [pets], status: { gateway_policy_scope: gateway }, products: [{ id: "p" }] }));
  assert.equal(read.limited, true);
  assert.deepEqual([read.products, read.backends, read.subscriptions], [[{ id: "p" }], [], []]);
  assert.deepEqual(policyScopes(read)[0], gateway);
});

test("a client limited to one API gets that API and only its policy", async () => {
  const read = await readSummary(gatewayOf({ apis: [pets] }));
  assert.deepEqual(read.apis, [pets]);
  assert.deepEqual(policyScopes(read), [pets.policy_scope]);
});

test("a client with no access, or a gateway in trouble, is an error", async () => {
  await assert.rejects(readSummary(gatewayOf({})), /refused apis/);
  await assert.rejects(readSummary(gatewayOf({ apis: [pets] }, 500)), /refused summary/);
});
