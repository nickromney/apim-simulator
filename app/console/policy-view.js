/* Which policies there are to edit, where each is read from, and what a policy document does at each stage.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 */

export const STAGES = [
  ['inbound', 'Inbound processing'],
  ['backend', 'Backend'],
  ['outbound', 'Outbound processing'],
];

export const scopeId = (scope) => `${scope.scope_type}:${scope.scope_name}`;
export const scopeLabel = (scope) => `${scope.scope_type} / ${scope.scope_name}`;

/** Every policy the gateway holds, outermost first: gateway, products, then each API and its operations, then routes. */
export function policyScopes(summary) {
  if (!summary) return [];
  const scopes = summary.gateway_policy_scope ? [summary.gateway_policy_scope] : [];
  for (const product of summary.products) scopes.push({ scope_type: 'product', scope_name: product.id });
  for (const api of summary.apis) {
    scopes.push(api.policy_scope);
    for (const operation of api.operations) scopes.push(operation.policy_scope);
  }
  for (const route of summary.routes) if (route.policy_scope) scopes.push(route.policy_scope);
  return scopes;
}

/** The policy the Design tab opens on: the selected operation's, else the API's, else the gateway's. */
export function scopeFor({ summary, api, operation }) {
  return operation?.policy_scope ?? api?.policy_scope ?? summary?.gateway_policy_scope ?? null;
}

/** Where a policy is read and saved. With effective, the inherited document, as a caller of productId would meet it. */
export function policyPath(scope, { effective = false, productId = '' } = {}) {
  const path = `/apim/management/policies/${scope.scope_type}/${encodeURIComponent(scope.scope_name)}`;
  if (!effective) return path;
  return `${path}?effective=true${productId ? `&product_id=${encodeURIComponent(productId)}` : ''}`;
}

/** The policy elements directly inside one stage, in order. */
export function stageNames(xml, stage) {
  const content = xml.match(new RegExp(`<${stage}\\b[^>]*>([\\s\\S]*?)<\\/${stage}\\s*>`, 'i'))?.[1];
  if (!content) return [];
  const names = [];
  let depth = 0;
  for (const match of content.matchAll(/<\/?([A-Za-z][\w:.-]*)\b[^>]*>/g)) {
    const token = match[0];
    if (token.startsWith('</')) {
      depth = Math.max(0, depth - 1);
    } else {
      if (depth === 0) names.push(match[1].replace(/^.+:/, ''));
      if (!token.endsWith('/>')) depth += 1;
    }
  }
  return names;
}

/** "rate-limit-by-key" as "Rate Limit By Key". */
export const displayName = (name) => name.replace(/-/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase());

export function stageSummary(xml, stage) {
  const names = stageNames(xml, stage);
  return names.length ? names.map(displayName).join(' · ') : 'No policies defined';
}
