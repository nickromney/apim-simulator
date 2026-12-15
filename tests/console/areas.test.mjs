import assert from "node:assert/strict";
import test from "node:test";

import {
  areaFromHash,
  cellText,
  draftFor,
  draftProblem,
  isResourceArea,
  menuItems,
  optionsFor,
  resources,
  saveBody,
} from "../../app/console/areas.js";

test("an address opens its page, and an unknown one opens the overview", () => {
  assert.equal(areaFromHash("#backends"), "backends");
  assert.equal(areaFromHash("#nowhere"), "overview");
  assert.equal(areaFromHash(""), "overview");
});

test("every table-and-form area is on the menu", () => {
  const areas = new Set(menuItems.map((item) => item.area));
  for (const area of Object.keys(resources)) assert.ok(areas.has(area), area);
  assert.equal(isResourceArea("backends"), true);
  assert.equal(isResourceArea("apis"), false);
});

test("a new form starts from each field's initial value", () => {
  assert.deepEqual(draftFor(resources["named-values"]), { display_name: "", value: "", secret: false });
  assert.equal(draftFor(resources.schemas).type, "json");
});

test("a form for a stored resource shows what was read", () => {
  const draft = draftFor(resources["named-values"], { display_name: "Key", value: "v", secret: true });
  assert.deepEqual(draft, { display_name: "Key", value: "v", secret: true });
});

test("a save sends back what was read with the form's values over it", () => {
  const item = { id: "b1", url: "http://old.test", description: "", type: "single" };
  const body = saveBody(resources.backends, { url: "http://new.test", description: "" }, item);
  assert.deepEqual(body, { id: "b1", url: "http://new.test", description: "", type: "single" });
});

test("a blank field that held nothing is sent as null, and read-only fields are dropped", () => {
  assert.equal(saveBody(resources.backends, { url: "", description: "" }).url, null);
  const body = saveBody(resources["policy-fragments"], { xml: "<fragment />" }, { workspace: "w", xml: "" });
  assert.equal("workspace" in body, false);
});

test("a table cell says something for every kind of value", () => {
  assert.equal(cellText(["a", "b"]), "a, b");
  assert.equal(cellText([]), "None");
  assert.equal(cellText(true), "Yes");
  assert.equal(cellText(false), "No");
  assert.equal(cellText(null), "—");
  assert.equal(cellText(3), "3");
});

test("a new product requires a subscription and is unpublished", () => {
  const draft = draftFor(resources.products);
  assert.equal(draft.require_subscription, true);
  assert.equal(draft.approval_required, false);
  assert.equal(draft.state, "not_published");
  assert.equal(draft.subscriptions_limit, "");
});

test("a number field is sent as a number, and as null when left blank", () => {
  const draft = { ...draftFor(resources.products), name: "Starter", subscriptions_limit: "3" };
  assert.equal(saveBody(resources.products, draft).subscriptions_limit, 3);
  assert.equal(saveBody(resources.products, { ...draft, subscriptions_limit: "" }).subscriptions_limit, null);
});

test("a number field takes only a positive whole number", () => {
  const draft = draftFor(resources.products);
  assert.equal(draftProblem(resources.products, draft), "");
  assert.equal(draftProblem(resources.products, { ...draft, subscriptions_limit: "12" }), "");
  for (const bad of ["0", "-1", "1.5", "two", "99999999999999999999"])
    assert.equal(
      draftProblem(resources.products, { ...draft, subscriptions_limit: bad }),
      "Subscription limit must be a positive whole number.",
      bad,
    );
});

test("approval is off whenever a subscription is not required", () => {
  const draft = { ...draftFor(resources.products), name: "Open", require_subscription: false, approval_required: true };
  assert.equal(saveBody(resources.products, draft).approval_required, false);
  assert.equal(saveBody(resources.products, { ...draft, require_subscription: true }).approval_required, true);
});

test("a product's stored fields survive a save that does not show them", () => {
  const item = { id: "p", name: "P", groups: ["developers"], workspace: "team", state: "published" };
  const body = saveBody(resources.products, { ...draftFor(resources.products, item), name: "P2" }, item);
  assert.deepEqual(body.groups, ["developers"]);
  assert.equal(body.workspace, "team");
  assert.equal(body.state, "published");
  assert.equal(body.name, "P2");
});

test("a choice shows its label, and a stored value outside the choices is kept", () => {
  const state = resources.products.fields.find((field) => field.name === "state");
  assert.deepEqual(optionsFor(state, "published").map((option) => option.label), ["Unpublished", "Published"]);
  assert.deepEqual(optionsFor(state, "retired").at(-1), { value: "retired", label: "retired" });
  const type = resources.schemas.fields.find((field) => field.name === "type");
  assert.deepEqual(optionsFor(type, "json"), [{ value: "json", label: "json" }, { value: "xml", label: "xml" }]);
});
