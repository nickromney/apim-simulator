/* Lines over time on one scale, drawn as inline SVG: a legend, the values under the pointer, and a
 * table of them all. Made once and given new data with update(), so a poll keeps what is open.
 */

import { h, table } from './dom.js';
import { axisTicks, clockTime, colourSlots, formatValue, lineRuns } from './monitoring-view.js';

const SVG = 'http://www.w3.org/2000/svg';
const HEIGHT = 220;
const MARGIN = { top: 12, right: 12, bottom: 26, left: 58 };
// With the colour, so that a line can be told from its neighbours without it.
const DASHES = ['', '7 4', '2 4', '10 3 2 3', '4 2', '12 5'];

function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value !== null && value !== undefined && value !== '') el.setAttribute(name, String(value));
  }
  el.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return el;
}

/** Returns {el, update({title, unit, timestamps, series: [{name, summary, values}], hints})}. */
export function lineChart() {
  let data = { title: '', unit: 'Count', timestamps: [], series: [], hints: {} };
  let width = 720;
  let at = null; // the index under the pointer, or reached with the arrow keys
  let slots = new Map();

  const caption = h('figcaption');
  const legend = h('ul', { class: 'chart-legend' });
  const svg = s('svg', { height: HEIGHT, role: 'img', tabindex: 0 });
  const tooltip = h('div', { class: 'chart-tooltip', role: 'status', hidden: true });
  const frame = h('div', { class: 'chart-frame' }, svg, tooltip);
  const tableSlot = h('div', { class: 'chart-table' });
  const el = h('figure', { class: 'chart' }, caption, legend, frame,
    h('details', null, h('summary', null, 'Show as a table'), tableSlot));

  const slot = (name) => (slots.get(name) ?? 0) % DASHES.length;
  const key = (name) => s('svg', { class: `chart-key chart-series-${slot(name)}`, width: 26, height: 8, 'aria-hidden': 'true' },
    s('line', { x1: 0, x2: 26, y1: 4, y2: 4, 'stroke-dasharray': DASHES[slot(name)] }));

  function draw() {
    const { unit, timestamps, series } = data;
    const last = timestamps.length - 1;
    const plotWidth = width - MARGIN.left - MARGIN.right;
    const plotHeight = HEIGHT - MARGIN.top - MARGIN.bottom;
    const ticks = axisTicks(Math.max(0, ...series.flatMap((item) => item.values.map((value) => value ?? 0))));
    const x = (index) => MARGIN.left + (last > 0 ? (index / last) * plotWidth : plotWidth / 2);
    const y = (value) => MARGIN.top + plotHeight * (1 - value / ticks[ticks.length - 1]);
    const labels = last < 0 ? [] : [...new Set([0, 0.25, 0.5, 0.75, 1].map((part) => Math.round(part * last)))];
    const shown = at === null || last < 0 ? null : Math.min(at, last);

    svg.setAttribute('width', String(width));
    svg.replaceChildren(
      ...ticks.map((tick) => s('g', null,
        s('line', { class: 'chart-grid', x1: MARGIN.left, x2: width - MARGIN.right, y1: y(tick), y2: y(tick) }),
        s('text', { x: MARGIN.left - 8, y: y(tick) + 4, 'text-anchor': 'end' }, formatValue(tick, unit)))),
      ...labels.map((index) => s('text', {
        x: x(index), y: HEIGHT - 8, 'text-anchor': index === 0 ? 'start' : index === last ? 'end' : 'middle',
      }, clockTime(timestamps[index]))),
      ...(shown === null ? [] : [s('line', {
        class: 'chart-crosshair', x1: x(shown), x2: x(shown), y1: MARGIN.top, y2: MARGIN.top + plotHeight,
      })]),
      ...series.map((item) => s('g', { class: `chart-series-${slot(item.name)}` },
        lineRuns(item.values).map((run) => (run.length === 1
          ? s('circle', { cx: x(run[0].index), cy: y(run[0].value), r: 4 })
          : s('polyline', {
            points: run.map(({ index, value }) => `${x(index)},${y(value)}`).join(' '),
            'stroke-dasharray': DASHES[slot(item.name)],
          }))),
        shown !== null && item.values[shown] != null && s('circle', { cx: x(shown), cy: y(item.values[shown]), r: 4 }))),
    );

    tooltip.hidden = shown === null;
    if (shown === null) return;
    tooltip.replaceChildren(
      h('strong', null, clockTime(timestamps[shown])),
      ...series.map((item) => h('span', null, key(item.name), ` ${item.name}: ${formatValue(item.values[shown], unit)}`)));
    const onRight = x(shown) > width / 2;
    tooltip.style.left = onRight ? '' : `${x(shown) + 12}px`;
    tooltip.style.right = onRight ? `${width - x(shown) + 12}px` : '';
  }

  const clamp = (index) => Math.max(0, Math.min(data.timestamps.length - 1, index));
  const move = (index) => {
    at = index;
    draw();
  };
  svg.addEventListener('pointermove', (event) => {
    const left = event.clientX - svg.getBoundingClientRect().left - MARGIN.left;
    const last = data.timestamps.length - 1;
    move(clamp(Math.round((left / (width - MARGIN.left - MARGIN.right)) * last)));
  });
  svg.addEventListener('pointerleave', () => move(null));
  svg.addEventListener('blur', () => move(null));
  svg.addEventListener('keydown', (event) => {
    const by = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!by) return;
    event.preventDefault();
    move(clamp((at ?? data.timestamps.length - 1) + by));
  });
  new ResizeObserver(([entry]) => {
    const next = Math.max(280, Math.floor(entry.contentRect.width));
    if (next === width) return;
    width = next;
    draw();
  }).observe(frame);

  function update(next) {
    data = { hints: {}, ...next };
    const { title, unit, timestamps, series, hints } = data;
    slots = colourSlots(series.map((item) => item.name), slots);
    caption.textContent = title;
    svg.setAttribute('aria-label', `${title}. Use the left and right arrow keys to read values.`);
    legend.hidden = series.length < 2;
    legend.replaceChildren(...series.map((item) => h('li', { title: hints[item.name] },
      key(item.name), ` ${item.name} `, h('strong', null, formatValue(item.summary, unit)))));
    tableSlot.replaceChildren(table(
      [
        { label: 'Time', value: (index) => clockTime(timestamps[index]) },
        ...series.map((item) => ({ label: item.name, value: (index) => formatValue(item.values[index], unit) })),
      ],
      timestamps.map((_, index) => index),
    ));
    draw();
  }

  return { el, update };
}
