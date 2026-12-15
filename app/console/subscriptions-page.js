/* Subscriptions: the keys callers send, the requests waiting for approval, and key rotation. */

import { confirmButton, h, stateMsg, table } from './dom.js';
import { decisionsFor, scopeText, stateClass, stateMark } from './subscription-view.js';

const reason = (error) => (error instanceof Error ? error.message : 'The gateway refused the request.');

/** A state with its symbol and meaning, so it reads without colour. */
function statePill(state) {
  const { symbol, meaning } = stateMark(state);
  return h('span', { class: `status-pill ${stateClass(state)}`, title: meaning },
    h('span', { 'aria-hidden': 'true' }, symbol), ` ${state}`,
    h('span', { class: 'visually-hidden' }, `: ${meaning}`));
}

/** Draw the page into root. ctx is {request}; returns the function that reads the list again. */
export function subscriptionsPage(root, ctx) {
  const url = '/apim/management/subscriptions';
  const message = h('p', { class: 'state', role: 'status' });
  const listSlot = h('div', null, stateMsg('Loading…', 'loading'));

  function say(text, kind = '') {
    message.className = `state ${kind}`;
    message.textContent = text;
  }

  async function load() {
    try {
      draw(await ctx.request(url));
    } catch (error) {
      listSlot.replaceChildren(stateMsg(reason(error), 'error'));
    }
  }

  async function change(action, done) {
    try {
      await action();
      say(done, 'ok');
      await load();
    } catch (error) {
      say(reason(error), 'error');
    }
  }

  function key(subscription, which) {
    const path = `${url}/${encodeURIComponent(subscription.id)}/rotate?key=${which}`;
    return h('div', { class: 'key' },
      h('code', null, subscription.keys[which]),
      confirmButton('Rotate',
        () => change(() => ctx.request(path, { method: 'POST' }),
          `Rotated the ${which} key of ${subscription.id}. Callers that send the old key are now refused.`),
        `Rotate the ${which} key of subscription ${subscription.id}? Callers that send the old key are refused straight away.`));
  }

  function draw(items) {
    listSlot.replaceChildren(table(
      [
        { label: 'Name', value: (item) => [h('strong', null, item.name), h('br'), h('span', { class: 'muted' }, item.id)] },
        {
          label: 'State',
          value: (item) => [
            statePill(item.state),
            h('div', { class: 'actions decisions' }, decisionsFor(item.state).map((decision) => h('button', {
              type: 'button',
              'aria-label': `${decision.label} ${item.id}`,
              onclick: () => change(
                () => ctx.request(`${url}/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: { state: decision.state } }),
                `${decision.done} subscription ${item.id}.`),
            }, decision.label))),
          ],
        },
        { label: 'Keys open', value: scopeText },
        { label: 'Primary key', value: (item) => key(item, 'primary') },
        { label: 'Secondary key', value: (item) => key(item, 'secondary') },
        {
          label: '',
          value: (item) => confirmButton('Delete',
            () => change(() => ctx.request(`${url}/${encodeURIComponent(item.id)}`, { method: 'DELETE' }),
              `Deleted subscription ${item.id}. Its keys are now refused.`),
            `Delete subscription ${item.id}? Its keys are refused straight away.`),
        },
      ],
      items,
      { empty: 'No subscriptions yet. Request one in the developer portal.' },
    ));
  }

  root.append(message, listSlot);
  return load;
}
