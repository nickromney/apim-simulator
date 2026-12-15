import assert from "node:assert/strict";
import test from "node:test";

import { SHORTCUTS, shortcutFor } from "../../app/console/shortcut-view.js";

const press = (key, more = {}) => ({ key, command: false, alt: false, shift: false, composing: false, ...more });
const page = { typing: false, listOpen: false };
const field = { typing: true, listOpen: false };

test("⌘ or Ctrl with Enter sends and with S saves, even from a field", () => {
  assert.equal(shortcutFor(press("Enter", { command: true }), field), "send");
  assert.equal(shortcutFor(press("s", { command: true }), field), "save");
  assert.equal(shortcutFor(press("S", { command: true }), page), "save");
  assert.equal(shortcutFor(press("s", { command: true, shift: true }), page), null);
  assert.equal(shortcutFor(press("k", { command: true }), page), null);
  assert.equal(shortcutFor(press("Enter"), field), null);
});

test("plain keys work only outside a field", () => {
  assert.equal(shortcutFor(press("?"), page), "help");
  assert.equal(shortcutFor(press("/"), page), "search");
  assert.deepEqual(shortcutFor(press("1"), page), { page: 0 });
  assert.deepEqual(shortcutFor(press("9"), page), { page: 8 });
  assert.equal(shortcutFor(press("0"), page), null);
  for (const key of ["?", "/", "3"]) assert.equal(shortcutFor(press(key), field), null);
  assert.equal(shortcutFor(press("1", { command: true }), page), null);
});

test("nothing fires while composing text, with Alt, or behind the open list", () => {
  assert.equal(shortcutFor(press("?", { composing: true }), page), null);
  assert.equal(shortcutFor(press("/", { alt: true }), page), null);
  const open = { typing: false, listOpen: true };
  assert.equal(shortcutFor(press("?"), open), "help");
  assert.equal(shortcutFor(press("2"), open), null);
  assert.equal(shortcutFor(press("s", { command: true }), open), null);
});

test("every shortcut is listed for the reader", () => {
  assert.equal(SHORTCUTS.length, 5);
  for (const [keys, action] of SHORTCUTS) assert.ok(keys && action);
});
