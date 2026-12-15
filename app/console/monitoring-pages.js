/* Analytics, Metrics and Logs: what the gateway recorded about the calls it answered.
 *
 * Each page reads again every few seconds while it is on screen, so a call shows up without Refresh.
 * The controls are drawn once; a poll redraws only the results under them.
 */

import { field, h, stateMsg, statusPill, table } from './dom.js';
import { lineChart } from './line-chart.js';
import {
  clockTime, filterLogs, formatBytes, formatValue, logColumns, metrics, outcomes, reports, timespans,
} from './monitoring-view.js';

const BASE = '/apim/management/monitoring';
const REFRESH_MS = 5000;
const LOG_LIMIT = 500;
const NO_CALLS = 'No calls in this time range. Call the gateway and they appear here within seconds.';

function choice(label, options, onchange, value) {
  const select = h('select', { onchange, value }, options.map((option) => h('option', { value: option.value }, option.label)));
  return { select, el: field(label, select) };
}

const timeRange = (onchange) => choice('Time range',
  timespans.map(({ seconds, label }) => ({ value: String(seconds), label })), onchange, '3600');

function notes() {
  const problem = h('p', { class: 'state error', role: 'status' });
  const kept = h('p', { class: 'monitoring-note' });
  return {
    el: h('div', null, problem, kept),
    set(error, truncated) {
      problem.textContent = error ? `Could not read from the gateway: ${error}` : '';
      kept.textContent = `The gateway keeps its latest 5,000 calls, and forgets them when it restarts.${
        truncated ? ' Older calls in this time range have been dropped, so these figures are too low.' : ''}`;
    },
  };
}

/** Reads path() now and every few seconds, and hands show(data, error) the answer to the latest path. */
function live(ctx, path, show) {
  let last = { path: '', data: null };
  const load = async () => {
    const asked = path();
    try {
      const data = await ctx.request(asked);
      if (asked !== path()) return;
      last = { path: asked, data };
      show(data, '');
    } catch (error) {
      if (asked !== path()) return;
      // What was read for this path stays on the page; what was read for another does not.
      show(last.path === asked ? last.data : null, error instanceof Error ? error.message : 'The gateway did not answer.');
    }
  };
  const timer = setInterval(() => {
    if (!document.hidden) load();
  }, REFRESH_MS);
  ctx.onLeave(() => clearInterval(timer));
  return { load, again: () => show(last.data, '') };
}

function reportTable(name, groups) {
  const { column, none } = reports[name];
  const count = (value) => value.toLocaleString();
  return h('div', { class: 'monitoring-table' }, table(
    [
      { label: column, value: (group) => h('span', { title: group.id }, group.name ?? none) },
      name === 'operations' && { label: 'API', value: (group) => group.api_name ?? '—' },
      { label: 'Requests', value: (group) => count(group.callCountTotal) },
      ...outcomes.map(({ key, label, meaning }) => ({ label, title: meaning, value: (group) => count(group[key]) })),
      { label: 'Average time', value: (group) => formatValue(group.apiTimeAvg, 'MilliSeconds') },
      { label: 'Backend time', value: (group) => formatValue(group.serviceTimeAvg, 'MilliSeconds') },
      {
        label: 'Cache hits',
        title: 'Calls a cache-lookup policy or the gateway cache answered, of those that looked',
        value: (group) => (group.cacheHitCount + group.cacheMissCount
          ? `${group.cacheHitCount} of ${group.cacheHitCount + group.cacheMissCount}` : '—'),
      },
      { label: 'Bandwidth', title: 'Request and response bodies whose length was declared', value: (group) => formatBytes(group.bandwidth) },
    ].filter(Boolean),
    groups,
  ));
}

export function analyticsPage(root, ctx) {
  let tab = 'timeline';
  const range = timeRange(() => feed.load());
  const tiles = h('dl', { class: 'monitoring-tiles' });
  const tabBar = h('div', { class: 'actions monitoring-tabs' });
  const content = h('div');
  const body = h('div', { hidden: true }, tiles, tabBar, content);
  const note = notes();
  const requests = lineChart();
  const times = lineChart();
  const tabs = [['timeline', 'Timeline'], ...Object.entries(reports).map(([name, { label }]) => [name, label])];

  function show(data, error) {
    note.set(error, data?.truncated);
    body.hidden = !data;
    if (!data) return;
    const timestamps = data.timeline.map((point) => point.timestamp);
    if (data.totals.callCountTotal === 0) content.replaceChildren(stateMsg(NO_CALLS));
    else if (tab === 'timeline') {
      requests.update({
        title: 'Requests',
        unit: 'Count',
        timestamps,
        hints: Object.fromEntries(outcomes.map(({ label, meaning }) => [label, meaning])),
        series: outcomes.map(({ key, label }) => ({
          name: label, summary: data.totals[key], values: data.timeline.map((point) => point[key]),
        })),
      });
      times.update({
        title: 'Average response time',
        unit: 'MilliSeconds',
        timestamps,
        series: [
          { name: 'Overall', summary: data.totals.apiTimeAvg, values: data.timeline.map((point) => point.apiTimeAvg) },
          // Refused and cached calls never reach a backend, so this can be the larger of the two.
          { name: 'Backend, when called', summary: data.totals.serviceTimeAvg, values: data.timeline.map((point) => point.serviceTimeAvg) },
        ],
      });
      // Left in place across polls, so a chart keeps its focus and its open table.
      if (content.firstChild !== requests.el) content.replaceChildren(requests.el, times.el);
    } else content.replaceChildren(reportTable(tab, data[tab]));
    const tile = (label, value, title) => h('div', { title }, h('dt', null, label), h('dd', null, value));
    tiles.replaceChildren(
      tile('Requests', data.totals.callCountTotal.toLocaleString()),
      ...outcomes.map(({ key, label, meaning }) => tile(label, data.totals[key].toLocaleString(), meaning)),
      tile('Average response time', formatValue(data.totals.apiTimeAvg, 'MilliSeconds')));
    for (const button of tabBar.children) button.setAttribute('aria-pressed', String(button.dataset.tab === tab));
  }
  tabBar.append(...tabs.map(([name, label]) => h('button', {
    type: 'button',
    'data-tab': name,
    onclick: () => {
      tab = name;
      feed.again();
    },
  }, label)));

  const feed = live(ctx, () => `${BASE}/analytics?timespan=${range.select.value}`, show);
  root.classList.add('monitoring');
  root.append(h('div', { class: 'monitoring-controls' }, range.el), body, note.el);
  return feed.load;
}

export function metricsPage(root, ctx) {
  // What was chosen for another metric may not be offered for this one, so the wish is kept apart.
  let wanted = 'Average';
  let split = '';
  const metric = () => metrics.find((item) => item.id === metricChoice.select.value) ?? metrics[0];
  const body = h('div');
  const note = notes();
  const chart = lineChart();
  const aggregation = h('select', { onchange: () => { wanted = aggregation.value; feed.load(); } });
  const dimension = h('select', { onchange: () => { split = dimension.value; feed.load(); } });
  const range = timeRange(() => feed.load());

  function offer() {
    const now = metric();
    aggregation.replaceChildren(...now.aggregations.map((item) => h('option', { value: item }, item)));
    aggregation.value = now.aggregations.find((item) => item === wanted) ?? now.aggregations[0];
    dimension.replaceChildren(h('option', { value: '' }, 'Nothing'), ...now.dimensions.map((item) => h('option', { value: item }, item)));
    dimension.value = now.dimensions.find((item) => item === split) ?? '';
  }
  const metricChoice = choice('Metric', metrics.map((item) => ({ value: item.id, label: item.label })), () => {
    offer();
    feed.load();
  }, metrics[0].id);
  offer();

  function path() {
    const query = new URLSearchParams({ metric: metric().id, aggregation: aggregation.value, timespan: range.select.value });
    if (dimension.value) query.set('split_by', dimension.value);
    return `${BASE}/metric-series?${query}`;
  }

  function show(data, error) {
    note.set(error, data?.truncated);
    if (!data) return body.replaceChildren();
    if (!data.series.some((item) => item.summary)) return body.replaceChildren(stateMsg(NO_CALLS));
    const label = metrics.find((item) => item.id === data.metric)?.label;
    const [only] = data.series.length === 1 ? data.series : [];
    chart.update({
      title: `${label}, ${data.aggregation.toLowerCase()}${only ? `: ${formatValue(only.summary, data.unit)}` : ''}${
        only && only.name !== data.metric ? ` (${only.name})` : ''}`,
      unit: data.unit,
      timestamps: data.timestamps,
      series: data.series,
    });
    if (chart.el.parentNode !== body) body.replaceChildren(chart.el);
  }

  const feed = live(ctx, path, show);
  root.classList.add('monitoring');
  root.append(
    h('div', { class: 'monitoring-controls' },
      metricChoice.el, field('Aggregation', aggregation), field('Split by', dimension), range.el),
    body, note.el);
  return feed.load;
}

function logCell(column, value) {
  if (value === null || value === '') return '—';
  if (column === 'TimeGenerated') return clockTime(String(value), true);
  if (column === 'ResponseCode') return statusPill(Number(value));
  if (column === 'TotalTime' || column === 'BackendTime') return formatValue(Number(value), 'MilliSeconds');
  return String(value);
}

export function logsPage(root, ctx) {
  let open = ''; // the row showing every column
  const filter = h('input', { type: 'search', placeholder: 'ApiId:shop ResponseCode:4xx LastErrorReason:Rate', oninput: () => feed.again() });
  const failedOnly = h('input', { type: 'checkbox', onchange: () => feed.again() });
  const range = timeRange(() => feed.load());
  const body = h('div');
  const note = notes();

  function row(item) {
    const id = `${item.TimeGenerated} ${item.CorrelationId}`;
    const cells = logColumns.map((column) => h('td', { title: column === 'Url' ? String(item.Url) : null },
      column === 'TimeGenerated'
        ? h('button', {
          type: 'button',
          class: 'link',
          'aria-expanded': String(open === id),
          onclick: () => {
            open = open === id ? '' : id;
            feed.again();
          },
        }, logCell(column, item[column]))
        : logCell(column, item[column])));
    return [
      h('tr', null, cells),
      open === id && h('tr', null, h('td', { colspan: logColumns.length },
        h('dl', { class: 'monitoring-details' }, Object.entries(item).map(([column, value]) => h('div', null,
          h('dt', null, column), h('dd', null, value === null ? '—' : String(value))))))),
    ];
  }

  function show(data, error) {
    note.set(error, data?.truncated);
    if (!data) return body.replaceChildren();
    const loaded = data.items;
    if (!loaded.length) return body.replaceChildren(stateMsg(NO_CALLS));
    const shown = filterLogs(failedOnly.checked ? loaded.filter((item) => item.IsRequestSuccess === false) : loaded, filter.value);
    body.replaceChildren(
      h('p', { class: 'monitoring-note', role: 'status' },
        `${shown.length} of ${loaded.length} shown${
          data.total > loaded.length ? `. These are the latest of ${data.total} calls in this range` : ''}. Choose a time to see every column.`),
      shown.length
        ? h('div', { class: 'table-wrap monitoring-table monitoring-logs' }, h('table', null,
          h('thead', null, h('tr', null, logColumns.map((column) => h('th', { scope: 'col' }, column)))),
          h('tbody', null, shown.map(row))))
        : stateMsg('No call matches this filter.'));
  }

  const feed = live(ctx, () => `${BASE}/gateway-logs?timespan=${range.select.value}&limit=${LOG_LIMIT}`, show);
  root.classList.add('monitoring');
  root.append(
    h('div', { class: 'monitoring-controls' },
      h('div', { class: 'monitoring-filter' }, field('Filter ApiManagementGatewayLogs', filter)),
      range.el,
      h('label', { class: 'check' }, failedOnly, ' Errors only')),
    body, note.el);
  return feed.load;
}
