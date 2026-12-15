/* API revisions and releases: what the tabs show for each and what they send.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 */

/** The path that calls one revision of an API: "/orders;rev=2/items". */
export function revisionPath(apiPath, revisionId, operationPath) {
  const prefix = `/${apiPath.replace(/^\/+|\/+$/g, '')};rev=${encodeURIComponent(revisionId)}`;
  const suffix = operationPath.split('?', 1)[0]?.replace(/^\/+|\/+$/g, '') ?? '';
  return suffix ? `${prefix}/${suffix}` : prefix;
}

/** One more than the highest numbered revision; "2" when none is numbered. */
export function nextRevisionId(revisions) {
  const numbers = revisions.map((revision) => Number(revision.id)).filter(Number.isInteger);
  return String(Math.max(1, ...numbers) + 1);
}

/** "Current · Online" */
export function revisionStatus(revision) {
  const online = revision.is_online === false ? 'Offline' : revision.is_online === true ? 'Online' : 'Online status unset';
  return `${revision.is_current ? 'Current' : 'Revision'} · ${online}`;
}

/** The revision a tab opens on: the one asked for, else the current one, else the first. */
export function pickRevision(revisions, preferredId) {
  return revisions.find((revision) => revision.id === preferredId)
    ?? revisions.find((revision) => revision.is_current) ?? revisions[0] ?? null;
}

/** What saving a revision sends. makeCurrent promotes it. */
export function revisionBody(draft, makeCurrent = false) {
  return {
    description: draft.description || null,
    is_online: draft.online,
    is_current: makeCurrent || undefined,
    definition: draft.definition,
  };
}

/** A release ID for promoting a revision that no release has yet: release-3, then release-3-2. */
export function releaseIdFor(revisionId, releases) {
  const base = `release-${revisionId}`;
  let id = base;
  for (let suffix = 2; releases.some((release) => release.id === id); suffix += 1) id = `${base}-${suffix}`;
  return id;
}

export const operationsOf = (definition) => definition?.operations ?? {};

/** "Snapshot includes 2 operations and 1 schemas." */
export function snapshotText(definition) {
  return `Snapshot includes ${Object.keys(operationsOf(definition)).length} operations and ${
    Object.keys(definition?.schemas ?? {}).length} schemas. Operation definitions are editable above; other operation and schema metadata remains in Settings.`;
}

/** The definition with one field of one operation changed. */
export function withOperationField(definition, operationId, name, value) {
  const operations = operationsOf(definition);
  return { ...definition, operations: { ...operations, [operationId]: { ...operations[operationId], [name]: value } } };
}
