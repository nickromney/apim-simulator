/* APIs: an explorer of APIs and their operations, and the tabs that work on the one selected. */

import { h, stateMsg } from './dom.js';
import { handoff } from './handoff.js';
import { apiMatches, firstCall, operationMatches } from './operation-test.js';
import { testMemory, testTab } from './test-tab.js';

const TABS = [
  ['policy', 'Design'],
  ['details', 'Settings'],
  ['test', 'Test'],
  ['versions', 'Versions'],
  ['revisions', 'Revisions'],
  ['changelog', 'Changelog'],
];
// These work on one API, so they wait for one to be selected.
const NEEDS_API = new Set(['versions', 'revisions', 'changelog']);

/** Draws the page into root. ctx is {request, setDirty, onLeave}; returns the function that reads the gateway again. */
export function apisPage(root, ctx) {
  let summary = null;
  let apiId = '';
  let operationId = '';
  let tab = 'test';
  let dirty = false;
  const memory = testMemory();

  const message = h('p', { class: 'state', role: 'status' });
  const say = (text, kind = '') => {
    message.className = `state ${kind}`;
    message.textContent = text;
  };
  const setDirty = (value) => {
    dirty = value;
    ctx.setDirty(value);
  };
  const discard = () => {
    if (dirty && !window.confirm('Discard unsaved changes?')) return false;
    setDirty(false);
    return true;
  };

  const search = h('input', { type: 'search', placeholder: 'Name, path, method…', oninput: () => drawLists() });
  const apiList = h('div', { class: 'tree' });
  const foot = h('p', { class: 'muted explorer-foot' });
  const operationList = h('div', { class: 'tree' });
  const heading = h('div', { class: 'work-heading' });
  const tabBar = h('nav', { class: 'actions work-tabs', 'aria-label': 'API workflow' });
  const tabBody = h('div');

  const selected = () => {
    const api = summary?.apis.find((item) => item.id === apiId) ?? null;
    return { summary, api, operation: api?.operations.find((item) => item.id === operationId) ?? null };
  };

  // Each tab draws itself into the slot from what is selected; tabs added later register here.
  const tabs = {
    test: (slot, sel) => testTab(slot, sel, { ...ctx, say }, memory),
  };

  function choose(nextApi, nextOperation, nextTab = tab) {
    if (!discard()) return;
    apiId = nextApi;
    operationId = nextOperation;
    tab = nextTab;
    say('');
    draw();
  }

  const item = (pressed, onclick, ...children) => h('button', { type: 'button', class: 'tree-item', 'aria-pressed': String(pressed), onclick }, children);

  function drawLists() {
    const { api } = selected();
    const apis = summary.apis.filter((entry) => apiMatches(entry, search.value));
    apiList.replaceChildren(...apis.map((entry) => item(entry.id === apiId, () => choose(entry.id, ''),
      h('span', null, h('strong', null, entry.name),
        h('small', null, `/${entry.path}${entry.api_version_set ? ` · ${entry.api_version ?? 'Original'}` : ''}`)),
      h('span', { class: 'badge', title: 'Operations' }, String(entry.operations.length)))));
    if (!apis.length) apiList.append(stateMsg(summary.apis.length ? 'No APIs match this search.' : 'No APIs yet.'));
    foot.textContent = `${summary.routes.length} routes · ${summary.products.length} products · ${summary.backends.length} backends`;
    operationList.replaceChildren(...(api
      ? [
        item(!operationId, () => choose(api.id, ''), 'All operations'),
        ...api.operations.filter((operation) => operationMatches(api, operation, search.value)).map((operation) => item(
          operation.id === operationId, () => choose(api.id, operation.id),
          h('span', { class: 'method-pill' }, operation.method),
          h('span', null, h('strong', null, operation.name), h('small', null, operation.url_template)))),
      ]
      : [stateMsg('Select an API to view its operations.')]));
  }

  function draw() {
    const sel = selected();
    const { api, operation } = sel;
    drawLists();
    heading.replaceChildren(
      h('p', { class: 'eyebrow' }, operation ? `${operation.method} operation` : api ? 'API' : 'APIs'),
      h('h2', null, operation?.name ?? api?.name ?? 'Select an API'),
      h('p', { class: 'muted' }, operation?.url_template
        ?? (api ? `/${api.path} · ${api.upstream_base_url || 'No upstream URL'}` : 'Select an API to begin.')));
    tabBar.replaceChildren(...TABS.map(([name, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(tab === name),
      disabled: NEEDS_API.has(name) && !api,
      onclick: () => choose(apiId, operationId, name),
    }, label)));
    if (tabs[tab]) tabs[tab](tabBody, sel);
    else {
      tabBody.replaceChildren(h('div', { class: 'card' },
        h('p', null, `${TABS.find(([name]) => name === tab)[1]} is not in this prototype yet.`),
        h('p', { class: 'muted' }, 'The React console still has it: run make up-ui and open http://localhost:3007.')));
    }
  }

  async function load() {
    summary = await ctx.request('/apim/management/summary');
    if (!summary.apis.some((item) => item.id === apiId)) {
      // Start on the call most likely to work, unless a recorded call is waiting to be edited.
      const first = handoff.manual ? null : firstCall(summary.apis, summary.products);
      apiId = first?.api.id ?? '';
      operationId = first?.operation.id ?? '';
    }
    if (handoff.manual) tab = 'test';
    draw();
  }

  root.append(h('div', { class: 'apis-layout' },
    h('aside', { class: 'card explorer', 'aria-label': 'API explorer' },
      h('h2', null, 'API explorer'),
      h('label', { class: 'field' }, h('span', null, 'Search APIs and operations'), search),
      apiList, foot),
    h('aside', { class: 'card', 'aria-label': 'Operations' }, h('h2', null, 'Operations'), operationList),
    h('section', { class: 'work' }, heading, tabBar, message, tabBody)));
  return load;
}
