/* The Design tab: what a policy does at each stage, its XML to edit, and the inherited policy a call really meets. */

import { field, h } from './dom.js';
import { policyEditor } from './policy-editor.js';
import { policyPath, policyScopes, scopeFor, scopeId, scopeLabel, STAGES, stageSummary } from './policy-view.js';
import { responsePanel } from './response-panel.js';
import { sameRequest } from './response-view.js';

const reason = (error, fallback) => (error instanceof Error ? error.message : fallback);

/**
 * Draws the tab into slot. sel is {summary, api, operation}; ctx is {request, say, setDirty, openTab(id)};
 * memory is the Test tab's, so the last request sent there can be sent again after a policy change.
 */
export function policyTab(slot, sel, ctx, memory) {
  const { summary, api, operation } = sel;
  const scopes = policyScopes(summary);
  let scope = scopeFor(sel);
  let effective = false;
  let productId = '';
  let saved = ''; // the scope's own XML as last read or saved
  let draft = '';
  let busy = false;
  let asked = 0; // only the newest read is shown
  const dirty = () => !effective && draft !== saved;

  const note = h('span', { role: 'status', class: 'muted' });
  const editorLabel = h('span', { class: 'field-label' });
  const editor = policyEditor((value) => {
    draft = value;
    sync();
  });
  const stageCards = STAGES.map(([key, label]) => {
    const names = h('strong');
    const kind = h('small', { class: 'muted' });
    const el = h('button', { type: 'button', class: 'stage-card', onclick: () => editor.focus() }, h('span', null, label), names, kind);
    return { key, names, kind, el };
  });
  const scopeSelect = h('select', { value: scope ? scopeId(scope) : '' },
    scopes.map((item) => h('option', { value: scopeId(item) }, scopeLabel(item))));
  const productSelect = h('select', null, h('option', { value: '' }, 'No product context'),
    summary.products.map((product) => h('option', { value: product.id }, `${product.name} (${product.id})`)));
  const toggle = h('button', { type: 'button' });
  const save = h('button', { type: 'submit', class: 'primary' }, 'Save policy');
  const resend = h('button', { type: 'button' });
  const revert = h('button', { type: 'button' }, 'Revert');
  const panel = responsePanel();
  panel.show(memory.result, memory.previous);

  function sync() {
    const shown = editor.value();
    for (const card of stageCards) {
      card.names.textContent = stageSummary(shown, card.key);
      card.kind.textContent = effective ? 'Effective policy stage' : 'Authored policy stage';
    }
    editorLabel.textContent = effective ? 'Effective XML · read only' : 'Editable XML';
    toggle.textContent = effective ? 'Edit scope policy' : 'Show effective policy';
    for (const el of [scopeSelect, productSelect, toggle]) el.disabled = busy || !scope;
    save.disabled = busy || effective || !dirty() || !scope;
    revert.hidden = !dirty();
    revert.disabled = busy;
    const last = memory.result?.request;
    resend.hidden = !last;
    resend.disabled = busy || effective || !scope;
    if (last) resend.textContent = `${dirty() ? 'Save and resend' : 'Resend'} ${last.method} ${last.path}`;
    ctx.setDirty(dirty());
  }
  const say = (text) => {
    note.textContent = text;
  };

  async function read() {
    const mine = ++asked;
    busy = true;
    editor.set('', { readOnly: true, label: effective ? 'Effective policy XML' : 'Policy XML' });
    say(effective ? 'Loading effective policy…' : `Loading ${scope.scope_type} policy…`);
    sync();
    try {
      const policy = await ctx.request(policyPath(scope, { effective, productId }));
      if (mine !== asked) return;
      editor.set(policy.xml, { readOnly: effective, label: effective ? 'Effective policy XML' : 'Policy XML' });
      if (effective) {
        say(`Effective policy for ${scopeLabel(scope)}${productId ? ` with ${productId}` : ''}.`);
      } else {
        // Compared as the textarea holds it: a textarea turns every line ending into a line feed.
        saved = draft = editor.value();
        say(`Loaded ${scope.scope_type} policy for ${scope.scope_name}.`);
      }
    } catch (error) {
      if (mine !== asked) return;
      say(reason(error, 'Unable to load policy.'));
    } finally {
      if (mine === asked) {
        busy = false;
        sync();
      }
    }
  }

  async function send(request) {
    say(`Sending ${request.method} ${request.path}.`);
    const result = await ctx.request('/apim/management/replay', { method: 'POST', body: request });
    memory.previous = memory.result && sameRequest(memory.result.request, result.request) ? memory.result.response : null;
    memory.result = result;
    panel.show(result, memory.previous);
    say(`Answered ${result.response.status_code}: ${request.method} ${request.path}.`);
  }

  /** Saves the draft if it has changed, then sends thenSend if one is given. */
  async function act(thenSend) {
    busy = true;
    sync();
    try {
      if (dirty()) {
        say(`Saving ${scope.scope_type} policy…`);
        const stored = await ctx.request(policyPath(scope), { method: 'PUT', body: { xml: draft } });
        editor.set(stored.xml);
        saved = draft = editor.value();
        say(`Saved ${scope.scope_type} policy for ${scope.scope_name}.`);
      }
      if (thenSend) await send(thenSend);
    } catch (error) {
      say(reason(error, 'Policy update failed.'));
    } finally {
      busy = false;
      sync();
    }
  }

  const leave = () => !dirty() || window.confirm('Discard the unsaved policy changes?');

  scopeSelect.addEventListener('change', () => {
    const next = scopes.find((item) => scopeId(item) === scopeSelect.value);
    if (!next || !leave()) {
      scopeSelect.value = scopeId(scope);
      return;
    }
    scope = next;
    effective = false;
    read();
  });
  productSelect.addEventListener('change', () => {
    productId = productSelect.value;
    if (effective) read();
  });
  toggle.addEventListener('click', () => {
    if (!effective && !leave()) return;
    effective = !effective;
    read();
  });
  revert.addEventListener('click', () => {
    if (leave()) read();
  });
  resend.addEventListener('click', () => act(memory.result.request));

  const form = h('form', { class: 'card form policy-form' },
    h('div', { class: 'stage-row', role: 'group', 'aria-label': 'Policy pipeline stages' },
      h('button', { type: 'button', class: 'stage-card stage-frontend', disabled: !api, onclick: () => ctx.openTab('details') },
        h('span', null, 'Frontend'),
        h('strong', null, operation ? `${operation.method} ${operation.url_template}` : api ? `/${api.path}` : 'API operation'),
        h('small', { class: 'muted' }, operation ? 'Operation definition' : 'API settings')),
      stageCards.map((card) => card.el)),
    h('div', { class: 'policy-toolbar' }, field('Policy scope', scopeSelect), field('Product context', productSelect), toggle),
    h('div', null, editorLabel, editor.el),
    h('div', { class: 'form-actions' }, save, resend, revert, note));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    act();
  });

  slot.replaceChildren(h('div', { class: 'policy-workspace' }, form, panel.el,
    h('p', { class: 'muted' }, h('strong', null, 'Supported scopes '),
      'Global, product, API, operation, and legacy route policies. Effective XML shows inherited policy order for the selected scope and product context.')));
  if (scope) read();
  else say('No policy scope is selected.');
}
