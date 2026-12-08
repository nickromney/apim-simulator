// Bearer-token sign-in for the management API. Tokens live in memory only: nothing here touches
// browser storage, and what is stored for the connection is limited to the gateway URL and a flag.

export type LocalClient = { baseUrl: string; clientId: string; clientSecret: string };

export const localDemoClient = { clientId: "local-dev-client", clientSecret: "local-dev-client-secret" } as const;

export class TokenError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;
type Issued = { key: string; token: string };

const sourceKey = (client: LocalClient) =>
  JSON.stringify([client.baseUrl.replace(/\/$/, ""), client.clientId.trim(), client.clientSecret]);

/** Renewal starts this long before a token expires (or at half its lifetime, for short ones). */
export const renewalMarginMs = 60_000;

export function tokenEndpoint(baseUrl: string): string {
  return `${baseUrl.replace(/\/$/, "")}/apim/oauth2/v2.0/token`;
}

/** Holds one local-client token, shares one in-flight fetch between callers, and renews it quietly. */
export class TokenSession {
  private issued: Issued | null = null;
  private inflight: { key: string; promise: Promise<string> } | null = null;
  private generation = 0;
  private timer: ReturnType<typeof setTimeout> | null = null;

  private readonly doFetch: FetchLike;

  constructor(doFetch: FetchLike = (input, init) => fetch(input, init)) {
    this.doFetch = doFetch;
  }

  /** The token held now, for redacting it from error text. */
  peek(): string {
    return this.issued?.token ?? "";
  }

  /** Forget the token and cancel renewal; a fetch still in flight will not be kept. */
  discard(): void {
    this.generation += 1;
    this.issued = null;
    this.inflight = null;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  /** The held token for this client, fetching one when there is none or another client's is held. */
  token(client: LocalClient): Promise<string> {
    const key = sourceKey(client);
    if (this.issued?.key === key) return Promise.resolve(this.issued.token);
    return this.fetchToken(client, key);
  }

  /**
   * Fetch a new token after `refused` was turned away. Callers already waiting on a fetch share it,
   * and a token that has replaced the refused one in the meantime is used as it is.
   */
  renew(client: LocalClient, refused?: string): Promise<string> {
    const key = sourceKey(client);
    if (refused && this.issued?.key === key && this.issued.token !== refused) return Promise.resolve(this.issued.token);
    if (this.inflight?.key === key) return this.inflight.promise;
    return this.fetchToken(client, key);
  }

  private fetchToken(client: LocalClient, key: string): Promise<string> {
    if (this.inflight?.key === key) return this.inflight.promise;
    if (this.issued && this.issued.key !== key) this.discard();
    const generation = this.generation;
    const promise = this.request(client)
      .then(({ token, lifetimeMs }) => {
        if (generation === this.generation) {
          this.issued = { key, token };
          this.scheduleRenewal(client, lifetimeMs);
        }
        return token;
      })
      .finally(() => {
        if (this.inflight?.promise === promise) this.inflight = null;
      });
    this.inflight = { key, promise };
    return promise;
  }

  private scheduleRenewal(client: LocalClient, lifetimeMs: number) {
    if (this.timer) clearTimeout(this.timer);
    const lead = Math.min(renewalMarginMs, lifetimeMs / 2);
    const delay = Math.min(Math.max(lifetimeMs - lead, 1000), 2_147_000_000);
    this.timer = setTimeout(() => {
      this.timer = null;
      // A failed quiet renewal is not reported: the next request fetches again and reports then.
      this.renew(client).catch(() => undefined);
    }, delay);
  }

  private async request(client: LocalClient): Promise<{ token: string; lifetimeMs: number }> {
    if (!client.clientId.trim() || !client.clientSecret)
      throw new TokenError(0, "Enter a client ID and client secret to connect.");
    const response = await this.doFetch(tokenEndpoint(client.baseUrl), {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "client_credentials",
        client_id: client.clientId.trim(),
        client_secret: client.clientSecret,
      }),
    }).catch(() => {
      throw new TokenError(
        0,
        `Cannot reach the gateway at ${client.baseUrl}. Check that it is running (make up) and allows this page's address.`,
      );
    });
    if (response.status === 401)
      throw new TokenError(401, "The gateway rejected the client ID or client secret. Check them and connect again.");
    if (response.status === 404)
      throw new TokenError(
        404,
        "This gateway has no token endpoint because it has no local clients. Paste a signed operator token instead.",
      );
    if (!response.ok) throw new TokenError(response.status, `The token request failed with status ${response.status}.`);
    const body = (await response.json().catch(() => null)) as { access_token?: unknown; expires_in?: unknown } | null;
    if (typeof body?.access_token !== "string" || !body.access_token)
      throw new TokenError(response.status, "The gateway's token response had no access token.");
    const seconds = typeof body.expires_in === "number" && body.expires_in > 0 ? body.expires_in : 300;
    return { token: body.access_token, lifetimeMs: seconds * 1000 };
  }
}

/**
 * Send a request with a bearer token. With a local client, a 401 fetches a new token once and sends
 * the request once more; a pasted operator token cannot be renewed, so its 401 is returned as it is.
 */
export async function sendWithToken(
  send: (token: string) => Promise<Response>,
  auth: { session: TokenSession; client: LocalClient } | { pasted: string },
): Promise<Response> {
  if ("pasted" in auth) return send(auth.pasted);
  const token = await auth.session.token(auth.client);
  const response = await send(token);
  if (response.status !== 401) return response;
  return send(await auth.session.renew(auth.client, token));
}

/** What is kept between visits: the gateway URL and whether the published demo client is in use. */
const FIRST_CONSOLE_PORT = 3007;
const FIRST_GATEWAY = "http://localhost:8000";

/** The gateway of the stack this console belongs to: both ports move by the same offset. */
export function defaultGateway(page: { hostname: string; port: string }): string {
  const offset = Number(page.port) - FIRST_CONSOLE_PORT;
  const local = page.hostname === "localhost" || page.hostname === "127.0.0.1";
  // 5173 is Vite's own port, and not an offset.
  return local && offset > 0 && offset <= 2000 ? `http://localhost:${8000 + offset}` : FIRST_GATEWAY;
}

function isLocal(baseUrl: string): boolean {
  try {
    return ["localhost", "127.0.0.1"].includes(new URL(baseUrl).hostname);
  } catch {
    return false;
  }
}

type Connection = { baseUrl: string; localDemo: boolean; ownClient: boolean };

export function serialiseConnection({ baseUrl, localDemo, ownClient }: Connection): string {
  return JSON.stringify({ baseUrl, localDemo, ownClient });
}

/** What to open with. Connects as the local demo, unless the gateway is elsewhere or you signed in as someone else. */
export function parseConnection(raw: string | null, defaultBaseUrl: string): Connection {
  let stored: Record<string, unknown> = {};
  try {
    stored = JSON.parse(raw ?? "{}") ?? {};
  } catch {
    // Unreadable settings are as good as none.
  }
  const ownClient = stored.ownClient === true;
  // Earlier consoles saved the first gateway's address whatever stack they belonged to.
  const assumed = !("ownClient" in stored) && stored.baseUrl === FIRST_GATEWAY;
  const baseUrl = typeof stored.baseUrl === "string" && !assumed ? stored.baseUrl : defaultBaseUrl;
  return { baseUrl, localDemo: !ownClient && (stored.localDemo === true || isLocal(baseUrl)), ownClient };
}

export function redactSecrets(text: string, secrets: readonly string[]): string {
  return secrets.reduce((value, secret) => (secret ? value.replaceAll(secret, "[redacted]") : value), text);
}
