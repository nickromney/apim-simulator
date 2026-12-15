/* The Settings tab: create an API, change it and its operations, import a specification, and mock a response. */

import {
  apiBody, apiDraft, asSentence, deleteApiQuestion, formatMockBody, IMPORT_FORMATS, importBody, importFormatFor, importSummary, METHODS, mockChoices,
  mockRequest, newApiDraft, newOperationDraft, operationBody, operationDraft, sameRepresentation, takenProblem,
} from './authoring-view.js';
import { confirmButton, field, h } from './dom.js';

const reason = (error) => (error instanceof Error ? error.message : 'The gateway refused the request.');
const enc = encodeURIComponent;

/** An input bound to one value of a draft. */
function text(draft, name, label, changed, attrs = {}) {
  const el = h('input', { autocomplete: 'off', value: draft[name], ...attrs });
  el.addEventListener('input', () => {
    draft[name] = el.value;
    changed();
  });
  return field(label, el);
}

function templateCheck(draft, changed) {
  const el = h('input', { type: 'checkbox', checked: draft.translate_required_query_parameters === 'template' });
  el.addEventListener('change', () => {
    draft.translate_required_query_parameters = el.checked ? 'template' : 'query';
    changed();
  });
  return h('label', { class: 'check' }, el, ' Include required query parameters in operation templates');
}

function title(heading, note, ...buttons) {
  return h('div', { class: 'form-title' },
    h('div', null, h('h3', null, heading), note && h('p', { class: 'muted' }, note)),
    h('div', { class: 'actions' }, buttons));
}

/** Whether the operation's policy mocks its response, read from the policy XML. */
function mockState(xml) {
  const document = new DOMParser().parseFromString(
    xml || '<policies><inbound/><backend/><outbound/><on-error/></policies>', 'application/xml');
  const inbound = Array.from(document.documentElement.children).find((element) => element.tagName === 'inbound');
  if (document.querySelector('parsererror') || document.documentElement.tagName !== 'policies' || !inbound)
    throw new Error('The operation policy cannot be safely edited. Check its XML in Design.');
  const mocks = Array.from(document.getElementsByTagName('mock-response'));
  const direct = mocks.filter((mock) => mock.parentElement === inbound);
  return {
    mock: direct.length === 1 ? direct[0] : null,
    error: mocks.length !== direct.length || direct.length > 1
      ? 'Mocking is configured conditionally or in multiple places. Edit the policy in Design.' : null,
  };
}

/**
 * Draws the tab into slot. sel is {summary, api, operation}; ctx is {request, say, setDirty, creating,
 * stopCreating(), reload(apiId, operationId)}.
 */
export function settingsTab(slot, sel, ctx) {
  const { api, operation } = sel;
  const marks = new Set(); // the forms on this tab that hold unsaved edits
  const mark = (name, on = true) => {
    if (on) marks.add(name);
    else marks.delete(name);
    ctx.setDirty(marks.size > 0);
  };
  // A save reads the gateway again and redraws the tab, so edits in the other forms would be lost.
  const settle = (name) => ![...marks].some((other) => other !== name)
    || window.confirm('Discard the unsaved changes in the other forms on this tab?');

  async function run(button, name, action) {
    if (!settle(name)) return;
    button.disabled = true;
    try {
      await action();
    } catch (error) {
      ctx.say(reason(error), 'error');
      button.disabled = false;
    }
  }

  // ---- A new API ----

  function createApi() {
    const draft = newApiDraft();
    const spec = { format: 'openapi+json', value: '', upstream: '' };
    const body = h('div');
    const cancel = () => h('button', { type: 'button', onclick: () => ctx.stopCreating() }, 'Cancel');
    const back = () => h('button', { type: 'button', onclick: () => show('choose') }, 'Back');
    const freeId = () => {
      const problem = takenProblem('an API', draft.id, sel.summary.apis);
      if (problem) throw new Error(problem);
      return draft.id.trim();
    };
    const fields = (changed) => [
      text(draft, 'name', 'Display name', changed),
      text(draft, 'id', 'Name (resource ID)', changed, { required: true }),
      text(draft, 'path', 'API URL suffix', changed, { required: true }),
      text(draft, 'upstream_base_url', 'Web service URL', changed, { placeholder: 'https://backend.example' }),
    ];

    function show(mode) {
      mark('api', false);
      if (mode === 'choose') {
        const option = (next, name, note) => h('button', { type: 'button', class: 'create-option', onclick: () => show(next) },
          h('strong', null, name), h('span', { class: 'muted' }, note));
        return body.replaceChildren(h('div', { class: 'card form' },
          title('Add API', 'Choose how to define the API in your local simulator.', cancel()),
          h('div', { class: 'create-options' },
            option('http', 'HTTP', 'Set an API suffix and web service URL, then add operations.'),
            option('openapi', 'OpenAPI', 'Import supported OpenAPI or Swagger content from a file or URL.'))));
      }
      const submit = h('button', { type: 'submit', class: 'primary', disabled: true }, 'Create API');
      const changed = () => {
        mark('api');
        submit.disabled = !draft.id.trim() || !draft.path.trim() || (mode === 'openapi' && !spec.value.trim());
      };
      let form;
      if (mode === 'http') {
        form = h('form', { class: 'card form' },
          title('API settings', 'Local API metadata and routing defaults.', back(), cancel(), submit),
          fields(changed),
          text(draft, 'upstream_path_prefix', 'Upstream path prefix', changed),
          templateCheck(draft, changed));
        form.addEventListener('submit', (event) => {
          event.preventDefault();
          run(submit, 'api', async () => {
            const id = freeId();
            await ctx.request(`/apim/management/apis/${enc(id)}`, { method: 'PUT', body: apiBody(draft) });
            mark('api', false);
            await ctx.reload(id, '');
            ctx.say(`Saved API ${id}.`, 'ok');
          });
        });
      } else {
        const url = h('input', { type: 'url', placeholder: 'https://example.com/openapi.yaml' });
        const file = h('input', { type: 'file', accept: '.json,.yaml,.yml,application/json,text/yaml,application/yaml' });
        url.addEventListener('input', () => {
          Object.assign(spec, { format: 'openapi-link', value: url.value });
          changed();
        });
        file.addEventListener('change', async () => {
          const chosen = file.files?.[0];
          if (!chosen) return;
          url.value = '';
          try {
            Object.assign(spec, { format: importFormatFor(chosen.name), value: await chosen.text() });
          } catch (error) {
            spec.value = '';
            ctx.say(error instanceof Error ? error.message : 'Unable to read specification file.', 'error');
          }
          changed();
        });
        form = h('form', { class: 'card form' },
          title('Create from OpenAPI', 'The API is saved first, then the specification creates its operations.', back(), cancel(), submit),
          fields(changed),
          field('Specification file', file),
          field('Or specification URL', url),
          templateCheck(draft, changed),
          h('p', { class: 'muted' }, 'Supported formats follow the simulator’s OpenAPI import endpoint.'));
        form.addEventListener('submit', (event) => {
          event.preventDefault();
          run(submit, 'api', async () => {
            const id = freeId();
            ctx.say(`Creating API ${id}…`);
            await ctx.request(`/apim/management/apis/${enc(id)}`, { method: 'PUT', body: apiBody(draft) });
            mark('api', false);
            let outcome;
            try {
              const result = await ctx.request(`/apim/management/apis/${enc(id)}/import`,
                { method: 'POST', body: importBody(draft, { ...spec, upstream: draft.upstream_base_url }) });
              outcome = [`Created ${id} and imported ${importSummary(result)}`, 'ok'];
            } catch (error) {
              outcome = [`API ${id} was created, but the OpenAPI import failed: ${asSentence(reason(error))} Fix the specification, then import it again under OpenAPI import.`, 'error'];
            }
            await ctx.reload(id, '');
            ctx.say(...outcome);
          });
        });
      }
      body.replaceChildren(form);
      form.querySelector('input').focus();
    }
    show('choose');
    return body;
  }

  // ---- The selected API ----

  function apiForm() {
    const draft = apiDraft(api);
    const submit = h('button', { type: 'submit', class: 'primary', disabled: true }, 'Save API');
    const changed = () => {
      mark('api');
      submit.disabled = !draft.path.trim();
    };
    const form = h('form', { class: 'card form' },
      title('API settings', 'Local API metadata and routing defaults.',
        confirmButton('Delete API', () => run(submit, 'api', async () => {
          await ctx.request(`/apim/management/apis/${enc(api.id)}`, { method: 'DELETE' });
          marks.clear();
          ctx.setDirty(false);
          await ctx.reload('', '');
          ctx.say(`Deleted API ${api.id}.`, 'ok');
        }), deleteApiQuestion(api)),
        submit),
      text(draft, 'id', 'Name (resource ID)', changed, { disabled: true }),
      text(draft, 'name', 'Display name', changed),
      text(draft, 'path', 'API URL suffix', changed, { required: true }),
      text(draft, 'upstream_base_url', 'Web service URL', changed, { placeholder: 'https://backend.example' }),
      text(draft, 'upstream_path_prefix', 'Upstream path prefix', changed),
      templateCheck(draft, changed));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      run(submit, 'api', async () => {
        const path = `/apim/management/apis/${enc(api.id)}`;
        const [existing, policy] = await Promise.all([ctx.request(path), ctx.request(`/apim/management/policies/api/${enc(api.id)}`)]);
        await ctx.request(path, { method: 'PUT', body: apiBody(draft, existing, policy.xml) });
        mark('api', false);
        await ctx.reload(api.id, operation?.id ?? '');
        ctx.say(`Saved API ${api.id}.`, 'ok');
      });
    });
    return form;
  }

  function importForm() {
    // Filled in, because an import without it takes the document's https server, or none at all.
    const spec = { format: 'openapi+json', value: '', upstream: api.upstream_base_url ?? '' };
    const submit = h('button', { type: 'submit', class: 'primary', disabled: true }, 'Import and update API');
    const changed = () => {
      mark('import');
      submit.disabled = !spec.value.trim();
    };
    const format = h('select', { value: spec.format }, IMPORT_FORMATS.map(([value, label]) => h('option', { value }, label)));
    format.addEventListener('change', () => {
      spec.format = format.value;
      changed();
    });
    const value = h('textarea', { rows: 8, spellcheck: 'false', placeholder: 'Paste the document, or enter a link for a link format.' });
    value.addEventListener('input', () => {
      spec.value = value.value;
      changed();
    });
    const form = h('form', { class: 'form' },
      h('div', { class: 'form-row even' }, field('Document format', format),
        text(spec, 'upstream', 'Web service URL after the import', changed, { placeholder: 'The https server in the document' })),
      field('Specification or URL', value),
      h('div', { class: 'form-actions' }, submit),
      h('p', { class: 'muted' }, 'Import refreshes operations and schemas. Matching operation policies are retained. Clear the web service URL to use the https server in the document.'));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      run(submit, 'import', async () => {
        ctx.say(`Importing OpenAPI document into ${api.id}…`);
        const result = await ctx.request(`/apim/management/apis/${enc(api.id)}/import`, { method: 'POST', body: importBody(api, spec) });
        mark('import', false);
        await ctx.reload(api.id, '');
        ctx.say(`Imported ${importSummary(result)}`, 'ok');
      });
    });
    const details = h('details', { class: 'card' },
      h('summary', null, h('strong', null, 'OpenAPI import'), ' ', h('span', { class: 'muted' }, 'Import OpenAPI 2 JSON or OpenAPI 3.0.x into this API.')),
      form);
    return details;
  }

  function operationForm(adding) {
    const existing = adding ? null : operation;
    const draft = existing ? operationDraft(existing) : newOperationDraft();
    const base = `/apim/management/apis/${enc(api.id)}/operations`;
    const submit = h('button', { type: 'submit', class: 'primary', disabled: !adding }, existing ? 'Save' : 'Create');
    const changed = () => {
      mark('operation');
      submit.disabled = !draft.id.trim();
    };
    if (adding) mark('operation');
    const method = h('select', { value: draft.method }, METHODS.map((name) => h('option', { value: name }, name)));
    method.addEventListener('change', () => {
      draft.method = method.value;
      changed();
    });
    const form = h('form', { class: 'card form' },
      title('Operation', existing ? `Editing ${existing.id}` : 'A new operation of this API.',
        adding
          ? h('button', { type: 'button', onclick: () => { mark('operation', false); operationSlot.replaceChildren(...operationArea(false)); } }, 'Cancel')
          : h('button', { type: 'button', onclick: () => { if (settle('')) { marks.clear(); operationSlot.replaceChildren(...operationArea(true)); } } }, 'Add operation'),
        existing && confirmButton('Delete', () => run(submit, 'operation', async () => {
          await ctx.request(`${base}/${enc(existing.id)}`, { method: 'DELETE' });
          mark('operation', false);
          await ctx.reload(api.id, '');
          ctx.say(`Deleted operation ${existing.id}.`, 'ok');
        }), `Delete operation ${existing.id} from API ${api.id}?`),
        submit),
      text(draft, 'id', 'Operation ID', changed, { disabled: Boolean(existing), required: true }),
      text(draft, 'name', 'Display name', changed),
      h('div', { class: 'form-row' }, field('Method', method), text(draft, 'url_template', 'URL template', changed, { required: true })),
      text(draft, 'description', 'Description', changed),
      existing && h('p', { class: 'muted' },
        `${existing.request?.representations?.length ?? 0} request representations · ${existing.request?.headers?.length ?? 0} headers · ${
          existing.request?.query_parameters?.length ?? 0} query`));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      run(submit, 'operation', async () => {
        const id = draft.id.trim();
        if (!existing && api.operations.some((item) => item.id.toLowerCase() === id.toLowerCase()))
          throw new Error(`There is already an operation with the ID ${id}. Select it in the list to edit it.`);
        const [stored, policy] = existing
          ? await Promise.all([ctx.request(`${base}/${enc(id)}`), ctx.request(`/apim/management/policies/operation/${enc(`${api.id}:${id}`)}`)])
          : [{}, { xml: '' }];
        await ctx.request(`${base}/${enc(id)}`, { method: 'PUT', body: operationBody(draft, stored, policy.xml) });
        mark('operation', false);
        await ctx.reload(api.id, id);
        ctx.say(`Saved operation ${id}.`, 'ok');
      });
    });
    return form;
  }

  function mockEditor() {
    const path = `/apim/management/apis/${enc(api.id)}/operations/${enc(operation.id)}`;
    const form = { status: '200', contentType: 'application/json', body: '{}', dirty: false };
    let items = [];
    let active = false;
    let policyError = null;
    const note = h('p', { role: 'status', class: 'state' }, 'Loading response examples…');
    const state = h('p');
    const selection = h('select');
    const status = h('input', { type: 'number', min: 100, max: 599 });
    const contentType = h('input', { autocomplete: 'off' });
    const body = h('textarea', { rows: 8, spellcheck: 'false' });
    const save = h('button', { type: 'button', class: 'primary' }, 'Save response example');
    const enable = h('button', { type: 'button' }, 'Enable mocking');
    const disable = h('button', { type: 'button' }, 'Disable mocking');
    const fieldset = h('fieldset', { class: 'form plain', disabled: true },
      field('Example', selection), h('div', { class: 'form-row' }, field('Status code', status), field('Content type', contentType)),
      field('Example body', body), h('div', { class: 'form-actions' }, save, enable, disable));

    const fill = () => {
      status.value = form.status;
      contentType.value = form.contentType;
      body.value = form.body;
      state.textContent = active ? 'Mocking is enabled on this operation.' : 'Mocking is not enabled on this operation.';
      enable.disabled = Boolean(policyError);
      disable.disabled = !active || Boolean(policyError);
    };
    const offer = (chosen) => {
      selection.replaceChildren(h('option', { value: 'new' }, 'New example'),
        ...items.map((item, index) => h('option', { value: String(index) }, `${item.status} · ${item.contentType} · ${item.name}`)));
      selection.value = chosen;
    };
    const take = (item) => Object.assign(form, item
      ? { status: String(item.status), contentType: item.contentType, body: formatMockBody(item) }
      : { status: '200', contentType: 'application/json', body: '{}' });
    const setDirty = (value) => {
      form.dirty = value;
      mark('mock', value);
    };
    for (const [el, name] of [[status, 'status'], [contentType, 'contentType'], [body, 'body']]) {
      el.addEventListener('input', () => {
        form[name] = el.value;
        setDirty(true);
      });
    }
    let shown = 'new';
    selection.addEventListener('change', () => {
      if (form.dirty && !window.confirm('Discard unsaved response example edits?')) {
        selection.value = shown;
        return;
      }
      shown = selection.value;
      setDirty(false);
      take(items[Number(shown)]);
      fill();
    });

    async function act(action) {
      const selected = selection.value === 'new' ? null : items[Number(selection.value)];
      const sent = mockRequest(action, form, selected);
      if (sent.problem) {
        note.className = 'state error';
        note.textContent = sent.problem;
        return;
      }
      fieldset.disabled = true;
      try {
        await ctx.request(`${path}/${sent.path}`, { method: 'PUT', body: sent.body });
        setDirty(false);
        await ctx.reload(api.id, operation.id);
        ctx.say(action === 'response' ? 'Response example saved.' : action === 'enable' ? 'Mocking enabled.' : 'Mocking disabled.', 'ok');
      } catch (error) {
        note.className = 'state error';
        note.textContent = reason(error);
        fieldset.disabled = false;
      }
    }
    save.addEventListener('click', () => act('response'));
    enable.addEventListener('click', () => act('enable'));
    disable.addEventListener('click', () => act('disable'));

    Promise.all([ctx.request(path), ctx.request(`/apim/management/policies/operation/${enc(`${api.id}:${operation.id}`)}`)])
      .then(([stored, policy]) => {
        const read = mockState(policy.xml);
        items = mockChoices(stored);
        const mockStatus = read.mock?.getAttribute('status-code');
        const mockType = read.mock?.getAttribute('content-type');
        const matching = items.findIndex((item) => sameRepresentation(item, mockStatus, mockType));
        const index = matching >= 0 ? matching : items.length ? 0 : -1;
        if (index >= 0) take(items[index]);
        else if (read.mock) Object.assign(form, { status: mockStatus ?? form.status, contentType: mockType ?? form.contentType });
        shown = index >= 0 ? String(index) : 'new';
        offer(shown);
        active = Boolean(read.mock);
        policyError = read.error;
        fieldset.disabled = false;
        note.className = policyError ? 'state error' : 'state';
        note.textContent = policyError ?? '';
        fill();
      })
      .catch((error) => {
        note.className = 'state error';
        note.textContent = reason(error);
      });

    return h('section', { class: 'card form', 'aria-label': 'Response example and mocking' },
      h('h3', null, 'Response example and mocking'), state,
      h('p', { class: 'muted' }, 'Mocking uses the first non-null example for the selected status and content type. Other examples are preserved.'),
      fieldset, note);
  }

  const operationSlot = h('div', { class: 'settings-column' });
  function operationArea(adding) {
    return [operationForm(adding), !adding && operation ? mockEditor() : ''];
  }

  if (ctx.creating) return slot.replaceChildren(createApi());
  if (!api) {
    return slot.replaceChildren(h('div', { class: 'card' }, h('strong', null, 'Select an API'),
      h('p', { class: 'muted' }, 'Choose one in the API explorer, or choose Add API to create one.')));
  }
  operationSlot.replaceChildren(...operationArea(false));
  slot.replaceChildren(h('div', { class: 'settings-layout' },
    h('div', { class: 'settings-column' }, apiForm(), importForm()), operationSlot));
}
