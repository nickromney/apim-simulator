/* One kind of resource: a list, and a form to add, change or delete one. Driven by areas.js. */

import { cellText, draftFor, saveBody } from './areas.js';
import { confirmButton, field, h, stateMsg, table } from './dom.js';

const reason = (error) => (error instanceof Error ? error.message : 'The gateway refused the request.');

function control(spec, value, masked) {
  if (spec.kind === 'checkbox') return h('input', { type: 'checkbox', name: spec.name, checked: value === true });
  if (spec.options) {
    const options = [...new Set([...spec.options, String(value)])];
    return h('select', { name: spec.name, required: spec.required, value: String(value) },
      options.map((option) => h('option', { value: option }, option || 'Not set')));
  }
  if (spec.kind === 'long')
    return h('textarea', { name: spec.name, rows: 12, spellcheck: 'false', required: spec.required, value: String(value) });
  return h('input', {
    name: spec.name, type: masked ? 'password' : 'text', autocomplete: 'off', required: spec.required, value: String(value),
  });
}

/** Draw the page into root. ctx is {request, setDirty}; returns the function that reads the list again. */
export function resourcePage(root, resource, ctx) {
  const url = `/apim/management/${resource.path}`;
  const message = h('p', { class: 'state', role: 'status' });
  const formSlot = h('div');
  const listSlot = h('div', null, stateMsg('Loading…', 'loading'));
  const add = h('button', { type: 'button', class: 'primary', disabled: true, onclick: () => open('new') },
    `Add ${resource.singular}`);
  let items = [];
  let dirty = false;

  function markDirty(value) {
    dirty = value;
    ctx.setDirty(value);
  }

  function say(text, kind = '') {
    message.className = `state ${kind}`;
    message.textContent = text;
  }

  function drawList() {
    listSlot.replaceChildren(table(
      [
        {
          label: 'ID',
          value: (item) => h('button', {
            type: 'button', class: 'link', 'aria-label': `Edit ${item.id}`, onclick: () => open(item),
          }, item.id),
        },
        ...resource.columns.map((column) => ({ label: column.label, value: (item) => cellText(item[column.name]) })),
      ],
      items,
      { empty: `None yet. Choose Add ${resource.singular} to create the first.` },
    ));
  }

  async function load() {
    try {
      items = await ctx.request(url);
      add.disabled = false;
      drawList();
    } catch (error) {
      listSlot.replaceChildren(stateMsg(reason(error), 'error'));
    }
  }

  async function change(action) {
    try {
      const done = await action();
      markDirty(false);
      formSlot.replaceChildren();
      say(done, 'ok');
      await load();
    } catch (error) {
      say(reason(error), 'error');
    }
  }

  function open(target) {
    if (dirty && !window.confirm('Discard unsaved changes?')) return;
    markDirty(false);
    say('');
    if (target === null) return formSlot.replaceChildren();
    const existing = target === 'new' ? undefined : target;
    const draft = draftFor(resource, existing);
    const id = h('input', { name: 'id', required: true, disabled: Boolean(existing), autocomplete: 'off', value: existing?.id ?? '' });
    const save = h('button', { type: 'submit', class: 'primary', disabled: true }, 'Save');
    const controls = new Map(resource.fields.map((spec) => [
      spec.name, control(spec, draft[spec.name], Boolean(spec.hiddenWhen && draft[spec.hiddenWhen])),
    ]));
    const form = h('form', { class: 'card form' },
      h('h3', null, existing ? `Edit ${existing.id}` : `New ${resource.singular}`),
      field('ID', id),
      resource.fields.map((spec) => (spec.kind === 'checkbox'
        ? h('label', { class: 'check' }, controls.get(spec.name), ' ', spec.label)
        : field(spec.label, controls.get(spec.name)))),
      h('div', { class: 'form-actions' },
        save,
        h('button', { type: 'button', onclick: () => open(null) }, 'Cancel'),
        existing && confirmButton('Delete', () => change(async () => {
          await ctx.request(`${url}/${encodeURIComponent(existing.id)}`, { method: 'DELETE' });
          return `Deleted ${resource.singular} ${existing.id}.`;
        }))));
    form.addEventListener('input', () => {
      save.disabled = false;
      markDirty(true);
      for (const spec of resource.fields)
        if (spec.hiddenWhen) controls.get(spec.name).type = controls.get(spec.hiddenWhen).checked ? 'password' : 'text';
    });
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const name = id.value.trim();
      if (!existing && items.some((item) => item.id.toLowerCase() === name.toLowerCase()))
        return say(`There is already a ${resource.singular} with the ID ${name}. Select it in the list to edit it.`, 'error');
      for (const spec of resource.fields) {
        const el = controls.get(spec.name);
        draft[spec.name] = spec.kind === 'checkbox' ? el.checked : el.value;
      }
      const body = saveBody(resource, draft, existing);
      change(async () => {
        await ctx.request(`${url}/${encodeURIComponent(name)}`, { method: 'PUT', body });
        return `Saved ${resource.singular} ${name}. ${resource.next(name, body)}`;
      });
    });
    formSlot.replaceChildren(form);
    (existing ? form.querySelector('input:not([disabled]), textarea, select') : id)?.focus();
  }

  root.append(h('div', { class: 'actions' }, add), message, formSlot, listSlot);
  return load;
}
