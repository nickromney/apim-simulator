/* The Versions tab: clone the selected API as a new version, in a new or an existing version set. */

import { versionRequest, versionSetText } from './authoring-view.js';
import { field, h } from './dom.js';

/** Draws the tab into slot. sel is {summary, api}; ctx is {request, say, setDirty, reload(apiId, operationId)}. */
export function versionsTab(slot, sel, ctx) {
  const { api, summary } = sel;
  const versionSets = summary.api_version_sets ?? [];
  const form = { versionId: '', label: '', setId: api.api_version_set ?? '', newSetId: '', scheme: 'Path', selector: '' };
  const setSlot = h('div', { class: 'form plain' });
  const submit = h('button', { type: 'submit', class: 'primary' }, 'Create version');
  const changed = () => {
    ctx.setDirty(true);
    ctx.say('');
  };
  const bound = (name, attrs = {}) => {
    const el = h('input', { autocomplete: 'off', required: true, value: form[name], ...attrs });
    el.addEventListener('input', () => {
      form[name] = el.value;
      changed();
    });
    return el;
  };

  function drawSet() {
    const set = versionSets.find((item) => item.id === form.setId);
    if (form.setId) {
      setSlot.replaceChildren(h('p', { class: 'muted' }, set
        ? versionSetText(set) : 'Version set details are unavailable. Refresh before creating a version.'));
      submit.disabled = !set;
      return;
    }
    submit.disabled = false;
    const scheme = h('select', { value: form.scheme }, ['Path', 'Header', 'Query'].map((name) => h('option', { value: name }, name)));
    scheme.addEventListener('change', () => {
      form.scheme = scheme.value;
      changed();
      drawSet();
    });
    setSlot.replaceChildren(
      field('Version set ID', bound('newSetId')),
      field('Versioning scheme', scheme),
      form.scheme === 'Path' ? '' : field(form.scheme === 'Header' ? 'Version header name' : 'Version query parameter name', bound('selector')));
  }

  const setChoice = h('select', { disabled: Boolean(api.api_version_set), value: form.setId },
    !api.api_version_set && h('option', { value: '' }, 'Create a version set'),
    form.setId && !versionSets.some((item) => item.id === form.setId) && h('option', { value: form.setId }, `${form.setId} (unavailable)`),
    versionSets.map((item) => h('option', { value: item.id }, item.id)));
  setChoice.addEventListener('change', () => {
    form.setId = setChoice.value;
    changed();
    drawSet();
  });

  const el = h('form', { class: 'card form' },
    h('h3', null, 'Create version'),
    h('p', { class: 'muted' }, `Clone ${api.name} with its operations, policies, and product associations. The new version can be edited independently.`),
    !api.api_version_set && h('p', { class: 'muted' }, 'The source API remains available as Original when its first version is created.'),
    field('Version API ID', bound('versionId')),
    field('Version label', bound('label', { placeholder: 'v2' })),
    field('Version set', setChoice),
    setSlot,
    h('div', { class: 'form-actions' }, submit));
  el.addEventListener('submit', async (event) => {
    event.preventDefault();
    const sent = versionRequest(form, versionSets);
    if (sent.problem) return ctx.say(sent.problem, 'error');
    submit.disabled = true;
    try {
      await ctx.request(`/apim/management/apis/${encodeURIComponent(api.id)}/versions`, { method: 'POST', body: sent.body });
      ctx.setDirty(false);
      await ctx.reload(sent.body.version_id, '');
      ctx.say(`Version ${sent.body.version_id} was created.`, 'ok');
    } catch (error) {
      ctx.say(`Could not create version: ${error instanceof Error ? error.message : String(error)}`, 'error');
      submit.disabled = false;
    }
  });
  drawSet();
  slot.replaceChildren(el);
}
