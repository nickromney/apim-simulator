/* Bearer-token sign-in for the management API, same origin only.
 *
 * The client secret and the token live in memory: nothing here touches browser storage, so a
 * reload signs in again. On localhost that happens by itself with the published demo client.
 */

export const TOKEN_PATH = '/apim/oauth2/v2.0/token';
export const localDemoClient = { clientId: 'local-dev-client', clientSecret: 'local-dev-client-secret' };

export class TokenError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function isLocalHost(hostname) {
  return hostname === 'localhost' || hostname === '127.0.0.1';
}

/** Exchange a local client's ID and secret for a token. doFetch is passed in so tests can stand in for it. */
export async function fetchToken(client, doFetch = (input, init) => fetch(input, init)) {
  if (!client.clientId.trim() || !client.clientSecret)
    throw new TokenError(0, 'Enter a client ID and client secret to connect.');
  const response = await doFetch(TOKEN_PATH, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      grant_type: 'client_credentials',
      client_id: client.clientId.trim(),
      client_secret: client.clientSecret,
    }),
  }).catch(() => {
    throw new TokenError(0, 'Cannot reach the gateway. Check that it is running (make up).');
  });
  if (response.status === 401)
    throw new TokenError(401, 'The gateway rejected the client ID or client secret. Check them and connect again.');
  if (response.status === 404)
    throw new TokenError(404, 'This gateway has no token endpoint because it has no local clients.');
  if (!response.ok) throw new TokenError(response.status, `The token request failed with status ${response.status}.`);
  const body = await response.json().catch(() => null);
  if (typeof body?.access_token !== 'string' || !body.access_token)
    throw new TokenError(response.status, "The gateway's token response had no access token.");
  return body.access_token;
}

/** Holds the signed-in client and its token, and shares one token fetch between callers. */
export class Session {
  constructor(doFetch) {
    this.doFetch = doFetch;
    this.client = null;
    this.held = '';
    this.inflight = null;
  }

  signIn(client) {
    this.signOut();
    this.client = client;
    return this.token();
  }

  signOut() {
    this.client = null;
    this.held = '';
    this.inflight = null;
  }

  /** The held token, fetching one when there is none. `refused` is a token the gateway just turned away. */
  token(refused) {
    if (!this.client) return Promise.reject(new TokenError(0, 'Sign in to use the management API.'));
    if (this.held && this.held !== refused) return Promise.resolve(this.held);
    if (this.inflight) return this.inflight;
    const client = this.client;
    const promise = fetchToken(client, this.doFetch)
      .then((token) => {
        if (this.client === client) this.held = token;
        return token;
      })
      .finally(() => {
        if (this.inflight === promise) this.inflight = null;
      });
    this.inflight = promise;
    return promise;
  }
}
