/* What a subscription's fields mean on the page.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 */

const STATES = {
  active: { symbol: '✓', meaning: 'Its keys are accepted' },
  submitted: { symbol: '…', meaning: 'Waiting for approval: its keys are refused until it is approved' },
  rejected: { symbol: '✕', meaning: 'The request was rejected: its keys are refused' },
  suspended: { symbol: '‖', meaning: 'Suspended: its keys are refused' },
  cancelled: { symbol: '✕', meaning: 'Cancelled: its keys are refused' },
  expired: { symbol: '✕', meaning: 'Expired: its keys are refused' },
};

/** What a state means without its colour: a symbol to show and a sentence for hover and screen readers. */
export function stateMark(state) {
  return STATES[state] ?? { symbol: '?', meaning: 'A state this console does not know' };
}

/** The tint a state takes, as one of the status pill's classes. */
export function stateClass(state) {
  if (state === 'active') return 'ok';
  return state === 'submitted' ? 'client-error' : 'server-error';
}

/** What the subscription's keys open. */
export function scopeText(subscription) {
  if (subscription.products?.length) return `${subscription.products.length === 1 ? 'Product' : 'Products'}: ${subscription.products.join(', ')}`;
  if (subscription.api_id) return `API: ${subscription.api_id}`;
  if (subscription.all_apis || subscription.service_scoped) return 'All APIs';
  return 'Nothing';
}

/** The decisions an operator can take on a subscription in this state: [{state, label, done}]. */
export function decisionsFor(state) {
  if (state !== 'submitted') return [];
  return [
    { state: 'active', label: 'Approve', done: 'Approved' },
    { state: 'rejected', label: 'Reject', done: 'Rejected' },
  ];
}
