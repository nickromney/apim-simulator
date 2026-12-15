/* DOM helpers for the console, copied from aifoundry-simulator's console.js and kept in step by hand.
 *
 * Every value reaches the page as a text node or an attribute; nothing is parsed as HTML.
 */

import { statusClass, statusMark } from './trace-view.js';

function flat(children) {
  return children
    .flat(Infinity)
    .filter((c) => c !== null && c !== undefined && c !== false)
    .map((c) => (c instanceof Node ? c : String(c)));
}

/** h('a', {href, onclick}, 'text', child...) — attributes, listeners, then children as text or nodes. */
export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  const props = {};
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith('on') && typeof value === 'function') el.addEventListener(name.slice(2), value);
    else if (name === 'value' || name === 'checked') props[name] = value;
    else el.setAttribute(name, value === true ? '' : String(value));
  }
  el.append(...flat(children));
  Object.assign(el, props); // after children, so a <select> has its options
  return el;
}

export function stateMsg(text, kind = '') {
  return h('p', { class: `state ${kind}` }, text);
}

/** columns: [{label, value: row => node|string}] */
export function table(columns, rows, { empty = 'Nothing to show.', caption } = {}) {
  if (!rows.length) return stateMsg(empty);
  return h(
    'div',
    { class: 'table-wrap' },
    h(
      'table',
      null,
      caption && h('caption', null, caption),
      h('thead', null, h('tr', null, columns.map((c) => h('th', { scope: 'col', title: c.title }, c.label)))),
      h('tbody', null, rows.map((row) => h('tr', null, columns.map((c) => h('td', null, c.value(row)))))),
    ),
  );
}

/** An HTTP status with its symbol and meaning, so it reads without colour. */
export function statusPill(status, label = String(status)) {
  const { symbol, meaning } = statusMark(status);
  return h('span', { class: `status-pill ${statusClass(status)}`, title: `${status}: ${meaning}` },
    h('span', { 'aria-hidden': 'true' }, symbol), ` ${label}`,
    h('span', { class: 'visually-hidden' }, ` ${meaning}`));
}

export function field(label, control, hint) {
  return h('label', { class: 'field' }, h('span', null, label), control, hint && h('small', null, hint));
}

export function toast(message, kind = 'info') {
  const el = h('div', { class: `toast ${kind}` }, message);
  document.getElementById('toasts').append(el);
  setTimeout(() => el.remove(), 6000);
}

/**
 * A destructive button. A click asks question in a dialog that names what will change;
 * the action runs only from the dialog's own button, which carries the same label.
 */
export function confirmButton(label, action, question) {
  const button = h('button', { type: 'button', class: 'danger' }, label);
  button.addEventListener('click', () => {
    const cancel = h('button', { type: 'button' }, 'Cancel');
    const go = h('button', { type: 'button', class: 'danger confirm' }, label);
    const dialog = h('dialog', { class: 'confirm-dialog', role: 'alertdialog', 'aria-describedby': 'confirm-question' },
      h('p', { id: 'confirm-question' }, question),
      h('div', { class: 'form-actions' }, go, cancel));
    document.body.append(dialog);
    dialog.addEventListener('close', () => {
      dialog.remove();
      if (button.isConnected) button.focus();
    });
    cancel.addEventListener('click', () => dialog.close());
    go.addEventListener('click', () => {
      dialog.close();
      action();
    });
    dialog.showModal();
    // Enter must not delete: start on Cancel.
    cancel.focus();
  });
  return button;
}
