/* The Test tab: a form built from the selected operation, a request written by hand, and the answer. */

import { field, h } from './dom.js';
import { handoff } from './handoff.js';
import { initialTestForm, operationTestParameters, operationTestPath, operationTestRequest } from './operation-test.js';
import { responsePanel } from './response-panel.js';
import { sameRequest } from './response-view.js';
import { answerKind } from './trace-view.js';

const METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'];
const prettyJson = (value) => JSON.stringify(value, null, 2);

/** What the tab keeps while the reader moves between operations and tabs. */
export function testMemory() {
  return {
    manual: { method: 'GET', path: '/api/health', headers: '{}', body: '', open: false },
    result: null,
    previous: null,
    operationKey: '', // the operation the form's values belong to
    form: null,
  };
}

/** Draws the tab into slot. sel is {summary, api, operation}; ctx is {request, say}. */
export function testTab(slot, sel, ctx, memory) {
  const { summary, api, operation } = sel;
  const panel = responsePanel();
  panel.show(memory.result, memory.previous);

  if (handoff.manual) {
    const { request, complete } = handoff.manual;
    handoff.manual = null;
    Object.assign(memory.manual, { method: request.method, path: request.path, headers: prettyJson(request.headers), body: '', open: true });
    ctx.say(complete
      ? 'Filled in from the trace. Add the body if there was one, then choose Run manual replay.'
      : 'This call was not traced, so only its method and path are known. Add any query, key or body, then choose Run manual replay.');
  }

  async function send(request, button) {
    button.disabled = true;
    ctx.say(`Sending ${request.method} ${request.path}.`);
    try {
      const result = await ctx.request('/apim/management/replay', { method: 'POST', body: request });
      memory.previous = memory.result && sameRequest(memory.result.request, result.request) ? memory.result.response : null;
      memory.result = result;
      panel.show(result, memory.previous);
      ctx.say(`Answered ${result.response.status_code}: ${request.method} ${request.path}.`, answerKind(result.response.status_code));
    } catch (error) {
      ctx.say(error instanceof Error ? error.message : 'The request could not be sent.', 'error');
    } finally {
      button.disabled = false;
    }
  }

  function operationForm() {
    // What was typed stays while the operation is the same, so a policy can be saved and the same request sent again.
    const key = JSON.stringify([api.id, api.schemas, operation]);
    if (memory.operationKey !== key) {
      memory.operationKey = key;
      memory.form = { ...initialTestForm(operation, api), subscriptionKey: '' };
    }
    const form = memory.form;
    const parameters = operationTestParameters(operation);
    const input = (kind, bag, parameter) => field(`${kind} · ${parameter.name}${parameter.required ? ' *' : ''}`, h('input', {
      autocomplete: 'off',
      value: bag[parameter.name] ?? '',
      placeholder: kind === 'Query' ? parameter.values?.join(' · ') : null,
      oninput: (event) => { bag[parameter.name] = event.target.value; },
    }));
    const key_ = h('input', {
      autocomplete: 'off', placeholder: 'Paste a subscription key', value: form.subscriptionKey,
      oninput: () => { form.subscriptionKey = key_.value; },
    });
    const saved = h('select', {
      'aria-label': 'Choose a saved key',
      onchange: () => {
        const [which, ...rest] = saved.value.split(':');
        const subscription = summary.subscriptions.find((item) => item.id === rest.join(':'));
        if (subscription) key_.value = form.subscriptionKey = subscription.keys[which];
        saved.value = '';
      },
    }, h('option', { value: '' }, 'Choose a saved key'),
    summary.subscriptions.flatMap((subscription) => ['primary', 'secondary'].map((which) => h('option',
      { value: `${which}:${subscription.id}` }, `${subscription.name} · ${which} · ${subscription.state}`))));
    const representation = operation.request?.representations?.[0];
    const submit = h('button', { type: 'submit', class: 'primary' }, 'Send request');
    const el = h('form', { class: 'card form test-form' },
      h('div', { class: 'form-title' },
        h('div', null, h('h3', null, 'Try this operation'),
          h('p', { class: 'muted' }, 'Values come from the operation template and imported request metadata.')),
        submit),
      h('div', { class: 'test-target' }, h('span', { class: 'method-pill' }, operation.method),
        h('code', null, operationTestPath(api.path, operation.url_template))),
      parameters.path.map((parameter) => input('Path', form.pathParams, parameter)),
      parameters.query.map((parameter) => input('Query', form.query, parameter)),
      (operation.request?.headers ?? []).map((parameter) => input('Header', form.headers, parameter)),
      field('Subscription key · optional', h('div', { class: 'key-row' }, key_, saved)),
      representation && field(`Request body · ${representation.content_type}`, h('textarea', {
        rows: 9, spellcheck: 'false', value: form.body, oninput: (event) => { form.body = event.target.value; },
      })),
      h('details', null, h('summary', null, 'Imported request metadata'),
        h('pre', null, prettyJson({
          parameters: operation.template_parameters ?? [],
          request: operation.request ?? null,
          responses: operation.responses ?? [],
        }))));
    el.addEventListener('submit', (event) => {
      event.preventDefault();
      send(operationTestRequest(api, operation, summary, form), submit);
    });
    return el;
  }

  function manualForm() {
    const manual = memory.manual;
    const bind = (name, el) => {
      el.value = manual[name];
      el.addEventListener('input', () => { manual[name] = el.value; });
      return el;
    };
    const submit = h('button', { type: 'submit' }, 'Run manual replay');
    const form = h('form', { class: 'form' },
      h('div', { class: 'form-row' },
        field('Method', bind('method', h('select', null, METHODS.map((method) => h('option', { value: method }, method))))),
        field('Path', bind('path', h('input', { autocomplete: 'off' })))),
      field('Headers (JSON)', bind('headers', h('textarea', { rows: 4, spellcheck: 'false' }))),
      field('Body', bind('body', h('textarea', { rows: 5, spellcheck: 'false' }))),
      h('div', { class: 'form-actions' }, submit));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      let headers;
      try {
        headers = JSON.parse(manual.headers || '{}');
      } catch {
        return ctx.say('Headers must be JSON, such as {"x-correlation-id": "demo"}.', 'error');
      }
      send({ method: manual.method, path: manual.path, headers, body_text: manual.body || undefined }, submit);
    });
    const details = h('details', { class: 'card manual-replay', open: manual.open }, h('summary', null, 'Manual replay'), form);
    details.addEventListener('toggle', () => { manual.open = details.open; });
    return details;
  }

  const manual = manualForm();
  slot.replaceChildren(h('div', { class: 'test-workspace' },
    h('div', { class: 'test-forms' },
      api && operation
        ? operationForm()
        : h('div', { class: 'card' }, h('strong', null, 'Select an operation'),
          h('p', { class: 'muted' }, 'Choose one in the list of operations to build a request from its metadata.')),
      manual),
    panel.el));
  if (memory.manual.open && !operation) manual.scrollIntoView({ block: 'center' });
}
