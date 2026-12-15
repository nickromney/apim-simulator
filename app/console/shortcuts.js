/* Keyboard shortcuts, and the list of them behind the Shortcuts button and the ? key. */

import { h } from './dom.js';
import { SHORTCUTS, shortcutFor } from './shortcut-view.js';

// Forms that send something rather than save it; Save must not trigger them.
const SENDS = '.test-form, .manual-replay form, .signin';

const visible = (el) => Boolean(el?.checkVisibility());

/** The form a shortcut acts on: the one the reader is in, else the policy being edited or the request being built. */
function currentForm() {
  return document.activeElement?.closest('form') ?? document.querySelector('.policy-form, .test-form');
}

/** Wires the keys to the page. button opens the list. */
export function installShortcuts(button) {
  const close = h('button', { type: 'button', 'aria-label': 'Close', title: 'Close' }, '✕');
  const list = h('dialog', { class: 'shortcuts-dialog', 'aria-labelledby': 'shortcuts-title' },
    h('header', null, h('h2', { id: 'shortcuts-title' }, 'Keyboard shortcuts'), close),
    h('dl', null, SHORTCUTS.map(([keys, action]) => h('div', null, h('dt', null, keys), h('dd', null, action)))));
  document.body.append(list);
  close.addEventListener('click', () => list.close());
  button.addEventListener('click', () => list.showModal());
  // A click on the backdrop lands on the dialog itself, as one on its padding does, so look at where it was.
  list.addEventListener('click', (event) => {
    if (event.target !== list) return;
    const box = list.getBoundingClientRect();
    const inside = event.clientX >= box.left && event.clientX <= box.right && event.clientY >= box.top && event.clientY <= box.bottom;
    if (!inside) list.close();
  });

  window.addEventListener('keydown', (event) => {
    // A question is waiting for an answer: no key acts on the page behind it.
    if (document.querySelector('dialog[open]:not(.shortcuts-dialog)')) return;
    const target = event.target instanceof Element ? event.target : null;
    const action = shortcutFor(
      { key: event.key, command: event.metaKey || event.ctrlKey, alt: event.altKey, shift: event.shiftKey, composing: event.isComposing },
      { typing: Boolean(target?.isContentEditable || target?.closest('input, textarea, select')), listOpen: list.open });
    if (!action) return;
    if (action === 'help') {
      if (list.open) list.close();
      else list.showModal();
    } else if (action === 'send' || action === 'save') {
      // Always ours on this page: the browser's own Save would save the HTML.
      event.preventDefault();
      const form = currentForm();
      if (!visible(form) || (action === 'save' && form.matches(SENDS))) return;
      // Clicking keeps the button's own rules: a disabled one does nothing.
      form.querySelector('button[type=submit]:not(:disabled)')?.click();
    } else if (action === 'search') {
      const search = [...document.querySelectorAll('#main input[type=search]')].find(visible);
      if (!search) return;
      event.preventDefault();
      search.focus();
    } else {
      document.querySelectorAll('#menu a')[action.page]?.click();
    }
  });
}
