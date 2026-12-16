/* Operator console for the APIM simulator: the shell, sign-in and page routing.
 *
 * No framework and no build step. Native ES modules, served by the gateway itself, so every
 * call is same-origin. Pages are chosen by the URL hash (#backends). Every value from the API
 * reaches the DOM as text (the h() helper in dom.js); nothing is parsed as HTML.
 */

import { apisPage } from './apis-page.js';
import { areaFromHash, isResourceArea, menu, menuItems, resources } from './areas.js';
import { isLocalHost, localDemoClient, pastedToken, Session, TokenError } from './auth.js';
import { field, h, stateMsg, toast } from './dom.js';
import { analyticsPage, logsPage, metricsPage } from './monitoring-pages.js';
import { resourcePage } from './resource-page.js';
import { installLayout, stackToggle } from './layout.js';
import { installShortcuts } from './shortcuts.js';
import { subscriptionsPage } from './subscriptions-page.js';
import { tracesPage } from './traces-page.js';

const main = document.getElementById('main');
const connection = document.getElementById('connection');
const signOut = document.getElementById('sign-out');
const session = new Session();

// What the overview counts, and the page each count opens. Keys are those of /apim/management/status.
const COUNTS = [
  ['apis', 'APIs', 'apis'],
  ['operations', 'operations', 'apis'],
  ['products', 'products', 'products'],
  ['subscriptions', 'subscriptions', 'subscriptions'],
  ['backends', 'backends', 'backends'],
  ['named_values', 'named values', 'named-values'],
  ['policy_fragments', 'policy fragments', 'policy-fragments'],
  ['users', 'users', 'users'],
];

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function setConnection(state, text) {
  connection.dataset.state = state;
  connection.textContent = text;
}

/** fetch + JSON with the bearer token. A 401 fetches a new token once and sends once more. */
async function request(path, { method = 'GET', body } = {}) {
  const send = async (token) => {
    const headers = { Accept: 'application/json', Authorization: `Bearer ${token}` };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    try {
      return await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store' });
    } catch {
      setConnection('down', 'Disconnected');
      throw new ApiError(0, 'Cannot reach the gateway. Check that it is running (make up).');
    }
  };
  let token;
  let response;
  try {
    token = await session.token();
    response = await send(token);
    if (response.status === 401) response = await send(await session.token(token));
  } catch (error) {
    if (error instanceof TokenError) showSignIn(error.status ? error.message : '');
    throw error;
  }
  setConnection('up', 'Connected');
  const text = await response.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = text; }
  }
  if (!response.ok) {
    if (response.status === 401) showSignIn('The gateway refused this client. Sign in again.');
    const detail = data && typeof data === 'object' ? data.detail ?? data.error?.message : data;
    throw new ApiError(response.status, typeof detail === 'string' && detail ? detail : `${response.status} ${response.statusText}`);
  }
  return data;
}

// ===== Sign-in (shown when there is no client, or the gateway refuses it) =====

let signInShown = false;
function leavePage() {
  if (leave) leave();
  leave = null;
}

function showSignIn(note) {
  if (signInShown) return;
  signInShown = true;
  refresh = null;
  leavePage();
  session.signOut();
  signOut.hidden = true;
  if (connection.dataset.state === 'up') setConnection('unknown', 'Signed out');
  const clientId = h('input', { name: 'client_id', autocomplete: 'off', required: true });
  const clientSecret = h('input', { name: 'client_secret', type: 'password', autocomplete: 'off', required: true });
  const problem = h('p', { class: 'state error', role: 'alert' }, note || '');
  const connect = async (client) => {
    try {
      await session.signIn(client);
      route();
    } catch (error) {
      problem.textContent = error.message;
    }
  };
  const form = h('form', { class: 'card form signin', 'aria-labelledby': 'signin-title' },
    h('h2', { id: 'signin-title' }, 'Sign in'),
    h('p', null, 'The management API takes a token issued to one of the gateway\'s local clients.'),
    h('p', { class: 'muted' }, 'The secret is kept in memory only and is forgotten when the page is reloaded.'),
    problem,
    field('Client ID', clientId),
    field('Client secret', clientSecret),
    h('div', { class: 'form-actions' },
      h('button', { type: 'submit', class: 'primary' }, 'Connect'),
      isLocalHost(window.location.hostname)
        && h('button', { type: 'button', onclick: () => connect(localDemoClient) }, 'Use the local demo client')));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    connect({ clientId: clientId.value, clientSecret: clientSecret.value });
  });
  const bearer = h('input', { name: 'token', type: 'password', autocomplete: 'off', required: true });
  const tokenProblem = h('p', { class: 'state error', role: 'alert' });
  const tokenForm = h('form', { class: 'card form signin', 'aria-labelledby': 'token-title' },
    h('h2', { id: 'token-title' }, 'Or use a token you already have'),
    h('p', null, 'Paste a signed operator token. The console shows what the token allows, such as a single API.'),
    tokenProblem,
    field('Signed token', bearer),
    h('div', { class: 'form-actions' }, h('button', { type: 'submit', class: 'primary' }, 'Connect with token')));
  tokenForm.addEventListener('submit', (event) => {
    event.preventDefault();
    try {
      session.signOut();
      session.client = { bearer: pastedToken(bearer.value) };
      route();
    } catch (error) {
      tokenProblem.textContent = error.message;
    }
  });
  main.replaceChildren(form, tokenForm);
  clientId.focus();
}

// ===== Pages =====

function pageOverview(root) {
  const counts = h('ul', { class: 'tiles' }, h('li', null, stateMsg('Loading…', 'loading')));
  root.append(
    h('section', { 'aria-labelledby': 'overview-steps' },
      h('h3', { id: 'overview-steps' }, 'Try these first'),
      h('ol', { class: 'steps' },
        h('li', null, h('h4', null, 'Connect ', h('span', { class: 'done' }, '✓ Done')),
          h('p', null, `This console is managing the gateway at ${window.location.origin}.`)),
        h('li', null, h('h4', null, 'Add a backend'),
          h('p', null, 'Name a service behind your APIs, for policies to send calls to.'),
          h('a', { class: 'button', href: '#backends' }, 'Open backends')),
        h('li', null, h('h4', null, 'Keep a setting in one place'),
          h('p', null, 'Add a named value and use it in any policy as {{name}}.'),
          h('a', { class: 'button', href: '#named-values' }, 'Open named values')))),
    h('section', { 'aria-labelledby': 'overview-counts' },
      h('h3', { id: 'overview-counts' }, 'On this gateway'), counts));
  return async () => {
    const status = await request('/apim/management/status').catch((error) => {
      if (error.status !== 403) throw error;
      return null;
    });
    if (!status) {
      // A client limited to some APIs may not count the rest, but may list its own.
      const apis = await request('/apim/management/apis').catch((error) => {
        if (error.status !== 403) throw error;
        return null;
      });
      if (!apis) return counts.replaceChildren(h('li', null, stateMsg('This sign-in may not read anything on this gateway.')));
      return counts.replaceChildren(h('li', null,
        h('a', { href: '#apis' }, h('strong', null, String(apis.length)), ` ${apis.length === 1 ? 'API' : 'APIs'} you can use`)));
    }
    document.title = `${status.service.display_name || status.service.name} · APIM simulator console`;
    counts.replaceChildren(...COUNTS.map(([key, label, area]) => h('li', null,
      h('a', { href: `#${area}` }, h('strong', null, String(status.counts[key] ?? 0)), ' ', label))));
  };
}

// ===== Routing =====

let refresh = null; // reads the visible page's data again
let leave = null; // stops what the visible page left running, such as a poll
let dirty = false;
let shownHash = window.location.hash;

function drawMenu(area) {
  document.getElementById('menu').replaceChildren(...menu.flatMap((group, index) => {
    const id = `menu-group-${index}`;
    const list = h('ul', group.group ? { 'aria-labelledby': id } : null, group.items.map((item) => h('li', null,
      h('a', { href: `#${item.area}`, 'aria-current': item.area === area ? 'page' : null }, item.label))));
    return group.group ? [h('h2', { id }, group.group), list] : [list];
  }));
}

function route() {
  if (dirty && window.location.hash !== shownHash) {
    if (!window.confirm('Discard unsaved changes?')) {
      window.history.replaceState(null, '', shownHash || '#overview');
      return;
    }
  }
  dirty = false;
  shownHash = window.location.hash;
  signInShown = false;
  leavePage();
  const area = areaFromHash(window.location.hash);
  const item = menuItems.find((entry) => entry.area === area);
  drawMenu(area);
  if (!session.client) {
    if (isLocalHost(window.location.hostname)) session.client = localDemoClient;
    else return showSignIn();
  }
  signOut.hidden = false;
  const body = h('div', { class: 'page-body' });
  main.replaceChildren(
    h('div', { class: 'page-title' }, h('h1', null, item.label), (area === 'apis' || area === 'traces') && stackToggle()),
    h('p', { class: 'summary' }, item.summary), body);
  const ctx = { request, setDirty: (value) => { dirty = value; }, onLeave: (stop) => { leave = stop; } };
  if (area === 'overview') refresh = pageOverview(body);
  else if (isResourceArea(area)) refresh = resourcePage(body, resources[area], ctx);
  else if (area === 'subscriptions') refresh = subscriptionsPage(body, ctx);
  else if (area === 'traces') refresh = tracesPage(body, ctx);
  else if (area === 'apis') refresh = apisPage(body, ctx);
  else if (area === 'analytics') refresh = analyticsPage(body, ctx);
  else if (area === 'metrics') refresh = metricsPage(body, ctx);
  else refresh = logsPage(body, ctx);
  runRefresh();
}

function runRefresh() {
  if (!refresh) return;
  refresh().catch((error) => {
    if (!signInShown) toast(error.message, 'error');
  });
}

installLayout(document.getElementById('menu-toggle'));
installShortcuts(document.getElementById('shortcuts'));
window.addEventListener('hashchange', route);
window.addEventListener('beforeunload', (event) => {
  if (dirty) event.preventDefault();
});
document.getElementById('refresh-now').addEventListener('click', () => {
  if (!dirty || window.confirm('Discard unsaved changes?')) route();
});
signOut.addEventListener('click', () => {
  if (dirty && !window.confirm('Discard unsaved changes?')) return;
  dirty = false;
  showSignIn('');
});
route();
