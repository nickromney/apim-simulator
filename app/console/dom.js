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

/** A destructive button: the first click arms it, a second click within 5 s runs the action. */
export function confirmButton(label, action, confirmLabel = `Confirm: ${label.toLowerCase()}`) {
  let timer = 0;
  const button = h('button', { type: 'button', class: 'danger' }, label);
  const disarm = () => {
    clearTimeout(timer);
    timer = 0;
    button.textContent = label;
    button.classList.remove('armed');
  };
  button.addEventListener('click', () => {
    if (!timer) {
      button.textContent = confirmLabel;
      button.classList.add('armed');
      timer = setTimeout(disarm, 5000);
      return;
    }
    disarm();
    action();
  });
  return button;
}
