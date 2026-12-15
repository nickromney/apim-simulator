import assert from "node:assert/strict";
import test from "node:test";

import {
  nextRevisionId, pickRevision, releaseIdFor, revisionBody, revisionPath, revisionStatus, snapshotText, withOperationField,
} from "../../app/console/revision-view.js";

test("a revision is called through ;rev= on the API path", () => {
  assert.equal(revisionPath("/orders/", "2", "/items/{id}?verbose=1"), "/orders;rev=2/items/{id}");
  assert.equal(revisionPath("orders", "draft 1", "/"), "/orders;rev=draft%201");
});

test("the next revision follows the highest numbered one", () => {
  assert.equal(nextRevisionId([{ id: "1" }, { id: "4" }, { id: "beta" }]), "5");
  assert.equal(nextRevisionId([{ id: "beta" }]), "2");
  assert.equal(nextRevisionId([]), "2");
});

test("a revision says whether it is current and online", () => {
  assert.equal(revisionStatus({ is_current: true, is_online: true }), "Current · Online");
  assert.equal(revisionStatus({ is_current: false, is_online: false }), "Revision · Offline");
  assert.equal(revisionStatus({}), "Revision · Online status unset");
});

test("the tab opens on the revision asked for, else the current one", () => {
  const revisions = [{ id: "1" }, { id: "2", is_current: true }, { id: "3" }];
  assert.equal(pickRevision(revisions, "3").id, "3");
  assert.equal(pickRevision(revisions, "9").id, "2");
  assert.equal(pickRevision([{ id: "1" }], "").id, "1");
  assert.equal(pickRevision([], ""), null);
});

test("saving a revision sends its snapshot, and promotes only when asked", () => {
  const draft = { description: "", online: false, definition: { path: "orders" } };
  assert.deepEqual(revisionBody(draft), { description: null, is_online: false, is_current: undefined, definition: { path: "orders" } });
  assert.equal(revisionBody(draft, true).is_current, true);
  assert.equal("is_current" in JSON.parse(JSON.stringify(revisionBody(draft))), false);
});

test("a promoted revision gets a release ID no release has", () => {
  assert.equal(releaseIdFor("3", []), "release-3");
  assert.equal(releaseIdFor("3", [{ id: "release-3" }, { id: "release-3-2" }]), "release-3-3");
});

test("an operation field changes in a copy of the snapshot", () => {
  const definition = { path: "orders", operations: { list: { method: "GET", url_template: "/" } }, schemas: { a: {} } };
  const changed = withOperationField(definition, "list", "method", "POST");
  assert.equal(changed.operations.list.method, "POST");
  assert.equal(changed.operations.list.url_template, "/");
  assert.equal(definition.operations.list.method, "GET");
  assert.match(snapshotText(definition), /^Snapshot includes 1 operations and 1 schemas\./);
  assert.match(snapshotText({}), /^Snapshot includes 0 operations and 0 schemas\./);
});
