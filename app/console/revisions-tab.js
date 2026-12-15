/* The Revisions tab: snapshot the API as a revision, edit and test a revision, and make one current.
 * The Changelog tab: publish a revision as a release and read what was released. */

import { METHODS, takenProblem } from './authoring-view.js';
import { field, h, stateMsg } from './dom.js';
import { responsePanel } from './response-panel.js';
import { sameRequest } from './response-view.js';
import {
  nextRevisionId, operationsOf, pickRevision, releaseIdFor, revisionBody, revisionPath, revisionStatus, snapshotText,
  withOperationField,
} from './revision-view.js';

const reason = (error, fallback) => (error instanceof Error ? error.message : fallback);
const enc = encodeURIComponent;

/**
 * Draws the Revisions tab into slot. sel is {api}; ctx is {request, say, setDirty, reload(apiId, operationId)};
 * memory is the Test tab's (its headers, body and last answer) plus the revision last shown.
 */
export function revisionsTab(slot, sel, ctx, memory) {
  const { api } = sel;
  const base = `/apim/management/apis/${enc(api.id)}`;
  let revisions = [];
  let draft = null; // {id, current, description, online, definition, operationId, testPath, withChangelog, notes}
  let dirty = false;
  const listSlot = h('div', { class: 'revision-list' });
  const editorSlot = h('div', { class: 'settings-column' });
  const newId = h('input', { autocomplete: 'off', required: true });
  const newDescription = h('input', { autocomplete: 'off' });
  const create = h('button', { type: 'submit', class: 'primary' }, 'Create revision');
  const panel = responsePanel();

  const setDirty = (value) => {
    dirty = value;
    ctx.setDirty(value);
  };
  const leave = () => !dirty || window.confirm('Discard the unsaved revision changes?');
  const fail = (fallback) => (error) => ctx.say(reason(error, fallback), 'error');

  async function load(preferredId) {
    revisions = await ctx.request(`${base}/revisions`);
    if (!newId.value) newId.value = nextRevisionId(revisions);
    const chosen = pickRevision(revisions, preferredId);
    if (chosen) await open(chosen.id);
    else {
      draft = null;
      drawList();
      editorSlot.replaceChildren(stateMsg('No revisions are available for this API.'));
    }
  }

  async function open(id) {
    const revision = await ctx.request(`${base}/revisions/${enc(id)}`);
    const definition = revision.definition ?? {};
    const operationId = Object.keys(operationsOf(definition))[0] ?? '';
    draft = {
      id: revision.id,
      current: Boolean(revision.is_current),
      description: revision.description ?? '',
      online: revision.is_online ?? true,
      definition,
      operationId,
      testPath: revisionPath(String(definition.path ?? api.path), revision.id, String(operationsOf(definition)[operationId]?.url_template ?? '/')),
      withChangelog: false,
      notes: '',
    };
    memory.revisionId = revision.id;
    setDirty(false);
    panel.show(null, null);
    drawList();
    drawEditor();
  }

  function drawList() {
    listSlot.replaceChildren(
      h('div', { class: 'form-title' }, h('h3', null, 'API revisions'),
        h('button', { type: 'button', onclick: () => { if (leave()) load(draft?.id).catch(fail('Unable to load API revisions.')); } }, 'Refresh')),
      ...revisions.map((revision) => h('button', {
        type: 'button', class: 'tree-item', 'aria-pressed': String(revision.id === draft?.id),
        onclick: () => { if (leave()) open(revision.id).catch(fail('Unable to load revision.')); },
      }, h('strong', null, revision.id), h('span', { class: 'muted' }, revision.description || 'No description'),
      h('small', { class: 'muted' }, revisionStatus(revision)))),
      revisions.length ? '' : h('p', { class: 'muted' }, 'No revisions are available for this API.'));
  }

  function drawEditor() {
    const save = h('button', { type: 'submit', class: 'primary', disabled: true }, 'Save revision');
    const promote = h('button', { type: 'button', hidden: draft.current }, 'Make current');
    const changed = () => {
      setDirty(true);
      save.disabled = false;
    };
    const bound = (get, set, attrs = {}) => {
      const el = h(attrs.rows ? 'textarea' : 'input', { autocomplete: 'off', spellcheck: 'false', value: get(), ...attrs });
      el.addEventListener('input', () => {
        set(el.value);
        changed();
      });
      return el;
    };
    const def = (name, label, attrs) => field(label, bound(() => String(draft.definition[name] ?? ''),
      (value) => { draft.definition = { ...draft.definition, [name]: value }; }, attrs));
    const check = (label, get, set) => {
      const el = h('input', { type: 'checkbox', checked: get() });
      el.addEventListener('change', () => {
        set(el.checked);
        changed();
      });
      return h('label', { class: 'check' }, el, ` ${label}`);
    };
    const notes = field('Change notes', bound(() => draft.notes, (value) => { draft.notes = value; }, { rows: 3 }));
    notes.hidden = true;

    // ---- The operations of the snapshot, and a request to one of them ----
    const operationSlot = h('div', { class: 'form plain' });
    const testPath = h('input', { autocomplete: 'off', value: draft.testPath, oninput: () => { draft.testPath = testPath.value; } });
    const setOperation = (name, value) => {
      draft.definition = withOperationField(draft.definition, draft.operationId, name, value);
      if (name === 'url_template') {
        testPath.value = draft.testPath = revisionPath(String(draft.definition.path ?? api.path), draft.id, value);
      }
    };
    function drawOperation() {
      const operation = operationsOf(draft.definition)[draft.operationId];
      if (!operation) return operationSlot.replaceChildren(h('p', { class: 'muted' }, 'This revision has no operations.'));
      const method = h('select', { value: String(operation.method ?? 'GET') }, METHODS.map((name) => h('option', { value: name }, name)));
      method.addEventListener('change', () => {
        setOperation('method', method.value);
        changed();
      });
      const text = (name, label, fallback = '') => field(label, bound(() => String(operation[name] ?? fallback), (value) => setOperation(name, value)));
      operationSlot.replaceChildren(text('name', 'Display name'),
        h('div', { class: 'form-row' }, field('Method', method), text('url_template', 'URL template', '/')),
        text('description', 'Description'));
    }
    const operationSelect = h('select', { value: draft.operationId },
      Object.keys(operationsOf(draft.definition)).map((id) => h('option', { value: id }, id)));
    operationSelect.addEventListener('change', () => {
      draft.operationId = operationSelect.value;
      panel.show(null, null);
      testPath.value = draft.testPath = revisionPath(String(draft.definition.path ?? api.path), draft.id,
        String(operationsOf(draft.definition)[draft.operationId]?.url_template ?? '/'));
      drawOperation();
    });
    drawOperation();

    const manual = memory.manual;
    const send = h('button', { type: 'button' }, 'Send request');
    send.addEventListener('click', async () => {
      const method = String(operationsOf(draft.definition)[draft.operationId]?.method ?? 'GET');
      let headers;
      try {
        headers = JSON.parse(manual.headers || '{}');
      } catch {
        return ctx.say('Headers must be JSON, such as {"x-correlation-id": "demo"}.', 'error');
      }
      send.disabled = true;
      ctx.say(`Sending ${method} ${draft.testPath}.`);
      try {
        const result = await ctx.request('/apim/management/replay',
          { method: 'POST', body: { method, path: draft.testPath, headers, body_text: manual.body || undefined } });
        memory.previous = memory.result && sameRequest(memory.result.request, result.request) ? memory.result.response : null;
        memory.result = result;
        panel.show(result, memory.previous);
        ctx.say(`Revision test completed: ${result.response.status_code} ${draft.testPath}.`, 'ok');
      } catch (error) {
        ctx.say(reason(error, 'Revision test failed.'), 'error');
      } finally {
        send.disabled = false;
      }
    });
    const hasOperation = Boolean(draft.operationId);

    async function put(makeCurrent) {
      await ctx.request(`${base}/revisions/${enc(draft.id)}`, { method: 'PUT', body: revisionBody(draft, makeCurrent) });
    }
    /** Runs a change, then shows the gateway's state again; what changes the live API redraws the whole page. */
    async function run(action, live, done) {
      for (const button of [save, promote]) button.disabled = true;
      try {
        await action();
        setDirty(false);
        if (live) await ctx.reload(api.id, sel.operation?.id ?? '');
        else await load(draft.id);
        ctx.say(done, 'ok');
      } catch (error) {
        ctx.say(reason(error, 'Unable to save API revision.'), 'error');
        promote.disabled = false;
        save.disabled = !dirty;
      }
    }
    promote.addEventListener('click', () => {
      const id = draft.id;
      if (!draft.withChangelog) return run(() => put(true), true, `Revision ${id} is now current.`);
      let releaseId = '';
      return run(async () => {
        await put(false);
        const releases = await ctx.request(`${base}/releases`);
        releaseId = releaseIdFor(id, releases);
        await ctx.request(`${base}/releases/${enc(releaseId)}`, { method: 'PUT', body: { revision: id, notes: draft.notes || null } });
      }, true, `Promoted revision ${id} and added a release to the changelog.`);
    });

    const form = h('form', { class: 'card form' },
      h('div', { class: 'form-title' },
        h('div', null, h('h3', null, `Revision ${draft.id}`), h('p', { class: 'muted' }, 'Edit this revision snapshot independently from the current API.')),
        h('div', { class: 'actions' }, save, promote)),
      !draft.current && check('Create changelog entry when promoting', () => draft.withChangelog, (value) => {
        draft.withChangelog = value;
        notes.hidden = !value;
        promote.textContent = value ? 'Promote and publish' : 'Make current';
      }),
      !draft.current && notes,
      field('Description', bound(() => draft.description, (value) => { draft.description = value; })),
      check('Online', () => draft.online, (value) => { draft.online = value; }),
      // A revision that is not current keeps the API's name and path: only the current one sets them.
      def('name', 'Display name', { disabled: !draft.current }),
      def('path', 'API URL suffix', { disabled: !draft.current }),
      def('upstream_base_url', 'Web service URL'),
      def('upstream_path_prefix', 'Upstream path prefix'),
      def('policies_xml', 'API policy XML', { rows: 14, class: 'mono' }),
      h('h3', null, 'Operations in this revision'),
      h('p', { class: 'muted' }, 'Operation changes are saved with this revision snapshot.'),
      hasOperation && field('Operation', operationSelect),
      operationSlot,
      h('p', { class: 'muted' }, snapshotText(draft.definition)));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const id = draft.id;
      run(() => put(false), draft.current, `Saved revision ${id}.`);
    });

    editorSlot.replaceChildren(form, hasOperation ? h('section', { class: 'card form' },
      h('div', { class: 'form-title' },
        h('div', null, h('h3', null, `Test revision ${draft.id}`), h('p', { class: 'muted' }, 'The request URL includes the selected API revision.')),
        send),
      field('Request URL path', testPath),
      h('div', { class: 'form-row even' },
        field('Headers (JSON)', h('textarea', { rows: 4, spellcheck: 'false', value: manual.headers, oninput: (event) => { manual.headers = event.target.value; } })),
        field('Request body', h('textarea', { rows: 4, spellcheck: 'false', value: manual.body, oninput: (event) => { manual.body = event.target.value; } }))),
      panel.el) : '');
  }

  const createForm = h('form', { class: 'card form revision-create' },
    h('div', null, h('h3', null, 'Create revision'),
      h('p', { class: 'muted' }, 'A new revision starts as a snapshot of the current API. Edit or promote it after creation.')),
    h('div', { class: 'form-row even' }, field('Revision identifier', newId), field('Description', newDescription)),
    h('div', { class: 'form-actions' }, create));
  createForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const id = newId.value.trim();
    if (!id) return;
    if (dirty) return ctx.say('Save or discard the selected revision edits before creating another revision.', 'error');
    if (revisions.some((revision) => revision.id === id)) return ctx.say(`Revision ${id} already exists. Choose a new identifier.`, 'error');
    create.disabled = true;
    try {
      await ctx.request(`${base}/revisions/${enc(id)}`, { method: 'PUT', body: { description: newDescription.value || null } });
      newId.value = '';
      newDescription.value = '';
      await load(id);
      ctx.say(`Created revision ${id} from the current API.`, 'ok');
    } catch (error) {
      ctx.say(reason(error, 'Unable to create API revision.'), 'error');
    } finally {
      create.disabled = false;
    }
  });

  editorSlot.replaceChildren(stateMsg('Loading revisions…'));
  slot.replaceChildren(h('div', { class: 'settings-column' }, createForm,
    h('div', { class: 'revision-layout' }, h('aside', { class: 'card' }, listSlot), editorSlot)));
  load(memory.revisionApi === api.id ? memory.revisionId : '').catch(fail('Unable to load API revisions.'));
  memory.revisionApi = api.id;
}

/** Draws the Changelog tab into slot. sel is {api}; ctx is {request, say, setDirty, reload(apiId, operationId)}. */
export function changelogTab(slot, sel, ctx) {
  const { api } = sel;
  const base = `/apim/management/apis/${enc(api.id)}`;
  const releaseId = h('input', { autocomplete: 'off', required: true });
  const revision = h('select', { required: true });
  const notes = h('textarea', { rows: 4 });
  const submit = h('button', { type: 'submit', class: 'primary' }, 'Create release');
  const list = h('div', { class: 'settings-column' }, stateMsg('Loading releases…'));
  for (const el of [releaseId, revision, notes]) el.addEventListener('input', () => ctx.setDirty(true));

  async function load() {
    const [revisions, releases] = await Promise.all([ctx.request(`${base}/revisions`), ctx.request(`${base}/releases`)]);
    const chosen = revision.value || revisions.find((item) => item.is_current)?.id || '';
    revision.replaceChildren(h('option', { value: '' }, revisions.length ? 'Choose a revision' : 'None yet: create one on the Revisions tab'),
      ...revisions.map((item) => h('option', { value: item.id }, `${item.id}${item.is_current ? ' · current' : ''}`)));
    revision.value = chosen;
    submit.disabled = !revisions.length;
    list.replaceChildren(...(releases.length
      ? releases.map((release) => h('article', { class: 'release-entry' },
        h('div', { class: 'form-title' }, h('strong', null, release.name || release.id), h('span', { class: 'muted' }, `Revision ${release.revision}`)),
        h('p', null, release.notes || 'No change notes provided.')))
      : [h('p', { class: 'muted' }, 'No releases have been published for this API.')]));
  }
  const fail = (error) => ctx.say(reason(error, 'Unable to load API releases.'), 'error');

  const form = h('form', { class: 'card form' },
    h('div', null, h('h3', null, 'Create release'),
      h('p', { class: 'muted' }, 'Publishing a release promotes its selected revision to current and records these notes.')),
    h('div', { class: 'form-row even' }, field('Release identifier', releaseId), field('Revision', revision)),
    field('Change notes', notes),
    h('div', { class: 'form-actions' }, submit));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const id = releaseId.value.trim();
    if (!id || !revision.value) return;
    submit.disabled = true;
    try {
      const problem = takenProblem('a release', id, await ctx.request(`${base}/releases`));
      if (problem) throw new Error(problem);
      const from = revision.value;
      await ctx.request(`${base}/releases/${enc(id)}`, { method: 'PUT', body: { revision: from, notes: notes.value || null } });
      ctx.setDirty(false);
      await ctx.reload(api.id, sel.operation?.id ?? '');
      ctx.say(`Created release ${id} from revision ${from}.`, 'ok');
    } catch (error) {
      ctx.say(reason(error, 'Unable to create API release.'), 'error');
      submit.disabled = false;
    }
  });

  slot.replaceChildren(h('div', { class: 'settings-column' }, form,
    h('section', { class: 'card' },
      h('div', { class: 'form-title' },
        h('div', null, h('h3', null, 'Change log'), h('p', { class: 'muted' }, `Published releases for ${api.name}.`)),
        h('button', { type: 'button', onclick: () => load().catch(fail) }, 'Refresh')),
      list)));
  load().catch(fail);
}
