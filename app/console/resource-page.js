/* One kind of resource: a list, and a form to add, change or delete one. Driven by areas.js. */

import { cellText, draftFor, draftProblem, optionsFor, saveBody } from './areas.js';
import { confirmButton, field, h, stateMsg, table } from './dom.js';

const reason = (error) => (error instanceof Error ? error.message : 'The gateway refused the request.');

function control(spec, value, masked) {
  if (spec.kind === 'checkbox') return h('input', { type: 'checkbox', name: spec.name, checked: value === true });
  if (spec.options) {
    return h('select', { name: spec.name, required: spec.required, value: String(value) },
      optionsFor(spec, String(value)).map((option) => h('option', { value: option.value }, option.label || 'Not set')));
  }
  if (spec.kind === 'long')
    return h('textarea', { name: spec.name, rows: spec.rows ?? 12, spellcheck: 'false', required: spec.required, value: String(value) });
  return h('input', {
    name: spec.name, type: masked ? 'password' : 'text', inputmode: spec.kind === 'number' ? 'numeric' : null,
    autocomplete: 'off', required: spec.required, value: String(value),
  });
}

function intro(spec) {
  return h('div', { class: 'page-intro' },
    spec.paragraphs.map((text) => h('p', null, text)),
    h('details', null, h('summary', null, spec.details.summary),
      h('ul', null, spec.details.points.map((text) => h('li', null, text)))),
    h('p', null, spec.links.map((link, index) => [
      index > 0 && ' · ',
      h('a', { href: link.href, target: '_blank', rel: 'noreferrer' }, `${link.label} ↗`),
    ])));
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
        ...resource.columns.map((column) => ({
          label: column.label,
          value: (item) => (column.text ? column.text(item[column.name]) : cellText(item[column.name])),
        })),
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

  /** The resources of another kind that this one holds, each with a button to add or remove it. */
  function membersOf(id) {
    const spec = resource.members;
    const slot = h('div', null, stateMsg('Loading…', 'loading'));
    const draw = async () => {
      try {
        const candidates = await ctx.request(`/apim/management/${spec.path}`);
        slot.replaceChildren(table(
          [
            { label: spec.singular, value: (item) => [item.name || item.id, ' ', h('span', { class: 'muted' }, item.id)] },
            { label: `In this ${resource.singular}`, value: (item) => cellText(item[spec.list].includes(id)) },
            {
              label: '',
              value: (item) => {
                const held = item[spec.list].includes(id);
                return h('button', {
                  type: 'button',
                  'aria-label': `${held ? 'Remove' : 'Add'} ${item.id}`,
                  onclick: async () => {
                    try {
                      await ctx.request(`${url}/${encodeURIComponent(id)}/${spec.path}/${encodeURIComponent(item.id)}`,
                        { method: held ? 'DELETE' : 'PUT' });
                      say(`${held ? 'Removed' : 'Added'} ${spec.singular} ${item.id} ${held ? 'from' : 'to'} ${resource.singular} ${id}.`, 'ok');
                      await draw();
                    } catch (error) {
                      say(reason(error), 'error');
                    }
                  },
                }, held ? 'Remove' : 'Add');
              },
            },
          ],
          candidates,
          { empty: `No ${spec.singular}s yet.` },
        ));
      } catch (error) {
        slot.replaceChildren(stateMsg(reason(error), 'error'));
      }
    };
    draw();
    return h('section', { class: 'members', 'aria-label': spec.label }, h('h3', null, spec.label), slot);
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
        }), `Delete ${resource.singular} ${existing.id}?`)));
    const follow = () => {
      for (const spec of resource.fields) {
        const el = controls.get(spec.name);
        if (spec.hiddenWhen) el.type = controls.get(spec.hiddenWhen).checked ? 'password' : 'text';
        if (spec.needs) {
          el.disabled = !controls.get(spec.needs).checked;
          if (el.disabled) el.checked = false;
        }
      }
    };
    follow();
    form.addEventListener('input', () => {
      save.disabled = false;
      markDirty(true);
      follow();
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
      const problem = draftProblem(resource, draft);
      if (problem) return say(problem, 'error');
      const body = saveBody(resource, draft, existing);
      change(async () => {
        await ctx.request(`${url}/${encodeURIComponent(name)}`, { method: 'PUT', body });
        return `Saved ${resource.singular} ${name}. ${resource.next(name, body)}`;
      });
    });
    formSlot.replaceChildren(form, existing && resource.members ? membersOf(existing.id) : '');
    (existing ? form.querySelector('input:not([disabled]), textarea, select') : id)?.focus();
  }

  root.append(resource.intro ? intro(resource.intro) : '', h('div', { class: 'actions' }, add), message, formSlot, listSlot);
  return load;
}
