import assert from "node:assert/strict";
import test from "node:test";

import { displayName, policyPath, policyScopes, scopeFor, scopeId, scopeLabel, stageNames, stageSummary } from "../../app/console/policy-view.js";

const summary = {
  gateway_policy_scope: { scope_type: "gateway", scope_name: "gateway" },
  products: [{ id: "starter" }],
  apis: [{
    id: "orders",
    policy_scope: { scope_type: "api", scope_name: "orders" },
    operations: [{ id: "list", policy_scope: { scope_type: "operation", scope_name: "orders:list" } }],
  }],
  routes: [{ name: "old", policy_scope: { scope_type: "route", scope_name: "old" } }, { name: "orders:list" }],
};

test("policies are listed outermost first", () => {
  assert.deepEqual(policyScopes(summary).map(scopeId), [
    "gateway:gateway", "product:starter", "api:orders", "operation:orders:list", "route:old",
  ]);
  assert.deepEqual(policyScopes(null), []);
  assert.equal(scopeLabel(summary.apis[0].policy_scope), "api / orders");
});

test("the Design tab opens on the policy of what is selected", () => {
  const [api] = summary.apis;
  assert.equal(scopeId(scopeFor({ summary, api, operation: api.operations[0] })), "operation:orders:list");
  assert.equal(scopeId(scopeFor({ summary, api, operation: null })), "api:orders");
  assert.equal(scopeId(scopeFor({ summary, api: null, operation: null })), "gateway:gateway");
  assert.equal(scopeFor({ summary: null }), null);
});

test("a policy is read from its scope, and the effective one may be read as a product's caller", () => {
  const scope = { scope_type: "operation", scope_name: "orders:get item" };
  assert.equal(policyPath(scope), "/apim/management/policies/operation/orders%3Aget%20item");
  assert.equal(policyPath(scope, { effective: true }), "/apim/management/policies/operation/orders%3Aget%20item?effective=true");
  assert.equal(policyPath(scope, { effective: true, productId: "a b" }),
    "/apim/management/policies/operation/orders%3Aget%20item?effective=true&product_id=a%20b");
  assert.equal(policyPath(scope, { productId: "starter" }), "/apim/management/policies/operation/orders%3Aget%20item");
});

const xml = `<policies>
  <inbound>
    <base />
    <rate-limit-by-key calls="5" renewal-period="60" counter-key="@(context.Subscription.Id)" />
    <choose>
      <when condition="@(true)">
        <set-header name="x" exists-action="override"><value>1</value></set-header>
      </when>
    </choose>
  </inbound>
  <backend><base /></backend>
  <outbound />
  <on-error>
    <base />
  </on-error>
</policies>`;

test("a stage lists the policies directly inside it", () => {
  assert.deepEqual(stageNames(xml, "inbound"), ["base", "rate-limit-by-key", "choose"]);
  assert.deepEqual(stageNames(xml, "backend"), ["base"]);
  assert.deepEqual(stageNames(xml, "outbound"), []);
  assert.deepEqual(stageNames("", "inbound"), []);
  assert.equal(displayName("rate-limit-by-key"), "Rate Limit By Key");
  assert.equal(stageSummary(xml, "inbound"), "Base · Rate Limit By Key · Choose");
  assert.equal(stageSummary(xml, "outbound"), "No policies defined");
});
