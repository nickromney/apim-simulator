/* Request traces: every call the gateway answered, and what it recorded about the traced ones.
 *
 * The lists follow the gateway while the page is open. A poll redraws the two lists only; the
 * filter box and the open trace are left alone, so typing and expanded steps survive it.
 */

import { h, stateMsg, statusPill } from './dom.js';
import { handoff } from './handoff.js';
import { filterRequests } from './request-filter.js';
import {
  formatMs,
  reasonText,
  relativeTime,
  resendRequest,
  timelineSections,
  timelineSpan,
} from './trace-view.js';

const POLL_MS = 3000;

function prettyJson(value) {
  return JSON.stringify(value, null, 2);
}

function traceText(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'string') return value;
  return typeof value === 'object' ? prettyJson(value) : String(value);
}

export function timeline(entries) {
  const sections = timelineSections(entries);
  if (!sections.length) return null;
  const span = timelineSpan(sections);
  return h('section', { class: 'trace-timeline', 'aria-label': 'Request timeline' },
    h('h3', null, 'Timeline'),
    sections.map((group) => h('div', { class: `timeline-section ${group.section}` },
      h('h4', null, group.label, ' ', h('span', null, String(group.steps.length))),
      h('ol', null, group.steps.map((step) => {
        const mark = h('span');
        mark.style.left = `${span > 0 && step.elapsedMs != null ? (step.elapsedMs / span) * 100 : 0}%`;
        return h('li', null, h('details', null,
          h('summary', null,
            h('strong', null, step.source),
            h('span', { class: 'timeline-message' }, step.message),
            h('span', { class: 'timeline-elapsed' }, step.elapsedMs == null ? '' : `+${formatMs(step.elapsedMs)}`),
            h('span', { class: 'timeline-track', 'aria-hidden': 'true' }, mark)),
          h('pre', null, typeof step.data === 'string' ? step.data : prettyJson(step.data))));
      })))));
}

function traceDetails(trace) {
  const steps = trace.policy_steps ?? [];
  const fact = (label, value) => h('div', null, h('dt', null, label), h('dd', null, traceText(value)));
  return h('div', { class: 'trace-overview' },
    h('div', { class: 'trace-heading' },
      h('div', null, h('span', { class: 'muted' }, trace.route), ' ',
        trace.status ? statusPill(trace.status) : 'Request trace'),
      h('span', { class: 'muted' }, trace.elapsed_ms != null ? `${trace.elapsed_ms} ms` : 'Duration unavailable')),
    h('dl', { class: 'trace-facts' },
      fact('Upstream', trace.upstream_url),
      fact('Correlation ID', trace.correlation_id),
      fact('Incoming host', trace.incoming_host),
      fact('Forwarded host', trace.forwarded_host)),
    timeline(trace.trace_entries ?? []),
    h('section', { class: 'policy-steps' },
      h('h3', null, 'Policy steps ', h('span', { class: 'muted' }, String(steps.length))),
      steps.length
        ? h('ol', null, steps.map((step) => {
          const { step: name, ...details } = step;
          return h('li', null, h('strong', null, typeof name === 'string' ? name : 'Policy step'),
            Object.keys(details).length ? h('pre', null, prettyJson(details)) : null);
        }))
        : h('p', { class: 'muted' }, 'No policy steps were recorded for this request.')),
    h('details', { class: 'raw-trace' }, h('summary', null, 'Raw trace JSON'), h('pre', null, prettyJson(trace))));
}

/** Draws the page into root and returns the function that reads its data again. */
export function tracesPage(root, { request, onLeave }) {
  let requests = [];
  let traces = [];
  let seenAt = Date.now();
  let selectedId = handoff.trace;
  handoff.trace = '';
  let shownId = null; // the trace the detail pane is showing

  const filter = h('input', {
    type: 'search',
    'aria-label': 'Filter requests',
    placeholder: 'Filter: echo status:4xx method:post api:demo slow:>200',
    oninput: () => drawRequests(),
  });
  const errorsOnly = h('input', { type: 'checkbox', onchange: () => drawRequests() });
  const shownCount = h('span', { role: 'status', class: 'muted' });
  const requestList = h('div', null, stateMsg('Loading…', 'loading'));
  const traceCount = h('span', { class: 'badge' });
  const traceList = h('ul', { class: 'trace-list' });
  const detail = h('div', { class: 'trace-detail card' });
  const layout = h('div', { class: 'trace-layout' }, traceList, detail);

  const select = (traceId) => {
    selectedId = traceId;
    drawRequests();
    drawTraces();
  };

  /** Fill in the manual request form from a listed call, for editing before it is sent again. */
  const editAndResend = (item) => {
    const trace = traces.find((entry) => entry.trace_id === item.trace_id);
    handoff.manual = resendRequest(item, trace?.trace_entries ?? []);
    window.location.hash = '#apis';
  };

  function drawRequests() {
    if (!requests.length) {
      shownCount.textContent = '';
      requestList.replaceChildren(stateMsg('No requests yet. Call the gateway and each request appears here within seconds.'));
      return;
    }
    const shown = filterRequests(requests, errorsOnly.checked ? `${filter.value} status:error` : filter.value);
    shownCount.textContent = `${shown.length} of ${requests.length}`;
    if (!shown.length) {
      requestList.replaceChildren(stateMsg('No request matches this filter.'));
      return;
    }
    requestList.replaceChildren(h('ol', { class: 'request-list' }, shown.map((item) => h('li', {
      class: item.trace_id && item.trace_id === selectedId ? 'request-row active' : 'request-row',
      'aria-current': item.trace_id && item.trace_id === selectedId ? 'true' : null,
    },
    statusPill(item.status_code),
    h('span', { class: 'request-method' }, item.method),
    h('span', { class: 'request-path', title: item.path }, item.path),
    h('span', { class: 'request-note' }, reasonText(item.reason) || item.route || ''),
    h('span', { class: 'request-duration' }, formatMs(item.duration_ms)),
    h('time', { datetime: item.time }, relativeTime(item.time, seenAt)),
    item.trace_id
      ? h('button', { type: 'button', class: 'link', onclick: () => select(item.trace_id) }, 'Open trace')
      : h('span', {
        class: 'request-untraced',
        title: 'Send a debug token in the Apim-Debug-Authorization header, or send it from the Test tab, to record a trace',
      }, 'not traced'),
    h('button', {
      type: 'button',
      class: 'link',
      title: item.trace_id
        ? 'Opens the Test tab with this call filled in, to change and send again'
        : 'Only the method and path were recorded: opens the Test tab with those filled in',
      onclick: () => editAndResend(item),
    }, 'Edit and resend')))));
  }

  function drawTraces() {
    traceCount.textContent = `${traces.length} recent`;
    layout.classList.toggle('none', !traces.length);
    const selected = traces.find((trace) => trace.trace_id === selectedId) ?? null;
    traceList.replaceChildren(...traces.map((trace) => h('li', null, h('button', {
      type: 'button',
      class: 'trace-chip',
      'aria-pressed': trace === selected ? 'true' : 'false',
      onclick: () => select(trace.trace_id),
    },
    h('strong', null, trace.route), ' ', statusPill(trace.status),
    h('small', null, `${trace.created_at} · ${trace.forwarded_proto || 'direct'}`)))));
    if (!traces.length) {
      traceList.replaceChildren(h('li', { class: 'muted' },
        h('p', null, 'No traces captured yet. Send again, above, traces the call it sends when its path matches an API. A call from elsewhere is '
          + 'traced when it carries a debug token in the ', h('code', null, 'Apim-Debug-Authorization'),
        ' header, as on Azure. Get a token for one API, valid for up to an hour, with your management bearer token:'),
        h('pre', null, 'curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" '
          + `-d '{"apiId":"<api-id>","purposes":["tracing"]}' `
          + `${window.location.origin}/apim/management/gateways/managed/listDebugCredentials`),
        h('p', null, 'A call refused for a missing subscription key is not recorded. This list updates by itself while it is open.')));
    }
    // The open trace is redrawn only when another is chosen: a trace does not change once recorded.
    const nextId = selected?.trace_id ?? '';
    if (nextId === shownId) return;
    if (selected) {
      shownId = nextId;
      detail.replaceChildren(traceDetails(selected));
    } else if (!selectedId || shownId === null) {
      shownId = '';
      detail.replaceChildren(stateMsg('Select a trace to inspect request, routing, and policy details.'));
    }
  }

  async function load() {
    // A client may be allowed one list and not the other, so each says for itself that it was refused.
    const allowed = (path) => request(path).catch((error) => {
      if (error.status === 403) return null;
      throw error;
    });
    const [requestLog, traceLog] = await Promise.all([
      allowed('/apim/management/monitoring/requests?limit=100'),
      allowed('/apim/management/traces'),
    ]);
    requests = requestLog?.items ?? [];
    traces = traceLog?.items ?? [];
    seenAt = Date.now();
    drawRequests();
    if (!requestLog) requestList.replaceChildren(stateMsg('This sign-in may not read the gateway\'s requests.'));
    if (traceLog) return drawTraces();
    traceCount.textContent = '';
    layout.classList.add('none');
    traceList.replaceChildren(h('li', null, stateMsg('This sign-in may not read traces.')));
    detail.replaceChildren();
  }

  root.append(
    h('section', { 'aria-labelledby': 'requests-title' },
      h('h3', { id: 'requests-title' }, 'Requests'),
      h('div', { class: 'request-filter' }, filter, h('label', { class: 'check' }, errorsOnly, 'Errors only'), shownCount),
      requestList),
    h('section', { 'aria-labelledby': 'traces-title' },
      h('h3', { id: 'traces-title' }, 'Trace ledger ', traceCount),
      layout));

  // Follow the gateway while the page is on screen. A failed poll is silent; the next one tries again.
  const timer = setInterval(() => {
    if (!document.hidden) load().catch(() => undefined);
  }, POLL_MS);
  onLeave(() => clearInterval(timer));
  return load;
}
