import assert from "node:assert/strict";
import test from "node:test";

import {
  areaFromHash,
  cellText,
  draftFor,
  isResourceArea,
  menuItems,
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
