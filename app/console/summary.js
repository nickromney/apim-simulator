/* What the APIs page works from, read in one call or, for a sign-in that may not make it, piece by piece.
 *
 * Pure: request is passed in, so `node --test` can stand in for the gateway.
 */

/**
 * The gateway's summary. A client that may not read subscription keys is refused it, so this reads the lists
 * it may have instead and leaves the rest empty. The gateway lists only the APIs a limited client covers.
 */
export async function readSummary(request) {
  try {
    return await request('/apim/management/summary');
  } catch (error) {
    if (error.status !== 403) throw error;
  }
  const allowed = (path, otherwise) => request(`/apim/management/${path}`).catch((error) => {
    if (error.status === 403) return otherwise;
    throw error;
  });
  // First and alone: a client refused this too has nothing to show, and the gateway's reason says so.
  const apis = await request('/apim/management/apis');
  const [status, products, backends, versionSets] = await Promise.all([
    allowed('status', {}), allowed('products', []), allowed('backends', []), allowed('api-version-sets', []),
  ]);
  return {
    limited: true,
    gateway_policy_scope: status.gateway_policy_scope ?? null,
    apis,
    products,
    backends,
    api_version_sets: versionSets,
    routes: [],
    subscriptions: [],
  };
}
