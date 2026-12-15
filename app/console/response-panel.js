/* One answer from the gateway: what came back, what changed since the last send, and how it got there. */

import { h, stateMsg, statusPill } from './dom.js';
import { handoff } from './handoff.js';
import {
  bodySize, curlCommand, formatBytes, headerValue, prettyJsonText, responseChanges, responseHint, statusLine,
} from './response-view.js';
import { formatMs } from './trace-view.js';
import { timeline } from './traces-page.js';

function copyButton(text, label) {
  const button = h('button', { type: 'button', 'aria-live': 'polite' }, label);
  button.addEventListener('click', () => {
    // The clipboard is missing on a plain-HTTP page that is not localhost.
    (navigator.clipboard?.writeText(text) ?? Promise.reject(new Error('no clipboard')))
      .then(() => { button.textContent = 'Copied'; })
      .catch(() => { button.textContent = 'Copy failed'; })
      .finally(() => setTimeout(() => { button.textContent = label; }, 2000));
  });
  return button;
}

/** Returns {el, show(result, previous)}: result is the replay endpoint's answer, previous the response before it. */
export function responsePanel() {
  const el = h('section', { class: 'response-panel card', 'aria-label': 'Response' });
  let raw = false;

  function show(result, previous) {
    if (!result) {
      el.replaceChildren(h('h3', null, 'Response'),
        stateMsg('Send a request to see its response and each step it took through the gateway.'));
      return;
    }
    const { request, response } = result;
    const text = response.body_text ?? '';
    const pretty = text ? prettyJsonText(text) : null;
    const shown = response.body_base64 ? `Binary body, shown as base64:\n${response.body_base64}` : (!raw && pretty) || text;
    const changes = previous ? responseChanges(previous, response) : null;
    const hint = responseHint(response);
    const facts = [
      result.elapsed_ms == null ? '' : formatMs(result.elapsed_ms),
      formatBytes(bodySize(response)),
      headerValue(response.headers, 'content-type'),
    ].filter(Boolean);
    const headers = Object.entries(response.headers);
    el.replaceChildren(...[
      h('div', { class: 'response-strip' },
        statusPill(response.status_code, statusLine(response.status_code)),
        h('span', null, facts.join(' · ')),
        h('code', { title: `${request.method} ${request.path}` }, `${request.method} ${request.path}`)),
      hint && h('p', { class: 'state' }, hint),
      changes && h('div', { class: 'response-changes' },
        h('strong', null, changes.length ? 'Changed since the last send' : 'Same answer as the last send'),
        changes.length > 0 && h('ul', null, changes.map((change) => h('li', null, change)))),
      h('div', { class: 'actions' },
        pretty && h('button', {
          type: 'button',
          'aria-pressed': String(raw),
          onclick: () => {
            raw = !raw;
            show(result, previous);
          },
        }, 'Raw'),
        text && copyButton(text, 'Copy body'),
        !request.body_base64 && copyButton(curlCommand(window.location.origin, request), 'Copy as curl'),
        result.trace_id && h('button', {
          type: 'button',
          onclick: () => {
            handoff.trace = result.trace_id;
            window.location.hash = '#traces';
          },
        }, 'Open full trace')),
      h('pre', { class: 'response-body' }, shown || '(empty body)'),
      h('details', { class: 'response-headers' }, h('summary', null, `Headers (${headers.length})`),
        h('table', null, h('tbody', null, headers.map(([name, value]) => h('tr', null,
          h('th', { scope: 'row' }, name), h('td', null, value)))))),
      result.trace
        ? timeline(result.trace.trace_entries ?? [])
        : stateMsg('The gateway recorded no trace for this call.'),
    ].filter(Boolean));
  }

  show(null, null);
  return { el, show };
}
