import assert from "node:assert/strict";
import test from "node:test";
import {
  defaultGateway,
  localDemoClient,
  parseConnection,
  redactSecrets,
  sendWithToken,
  serialiseConnection,
  TokenError,
  TokenSession,
} from "../src/management-auth.ts";

const client = { baseUrl: "http://gw:8000/", ...localDemoClient };
const json = (status, body) => new Response(JSON.stringify(body), { status });

function gateway(handler) {
  const calls = [];
  const doFetch = async (url, init) => {
    calls.push({ url, body: String(init.body), method: init.method });
    return handler(calls.length);
  };
  return { calls, session: new TokenSession(doFetch) };
}
const issue = (n) => json(200, { token_type: "Bearer", expires_in: 3600, access_token: `tok-${n}` });

test("one click connect posts the demo client credentials to the token endpoint", async () => {
  const { calls, session } = gateway(issue);
  try {
    assert.equal(await session.token(client), "tok-1");
    assert.equal(calls[0].url, "http://gw:8000/apim/oauth2/v2.0/token");
    assert.equal(calls[0].method, "POST");
    const form = new URLSearchParams(calls[0].body);
    assert.equal(form.get("grant_type"), "client_credentials");
    assert.equal(form.get("client_id"), "local-dev-client");
    assert.equal(form.get("client_secret"), "local-dev-client-secret");
    assert.equal(await session.token(client), "tok-1");
    assert.equal(calls.length, 1);
  } finally {
    session.discard();
  }
});

test("concurrent requests share one token fetch", async () => {
  const { calls, session } = gateway(issue);
  try {
    const tokens = await Promise.all([session.token(client), session.token(client), session.token(client)]);
    assert.deepEqual(tokens, ["tok-1", "tok-1", "tok-1"]);
    assert.equal(calls.length, 1);
  } finally {
    session.discard();
  }
});

test("a 401 fetches a new token once and retries the request once", async () => {
  const { calls, session } = gateway(issue);
  const seen = [];
  try {
    const response = await sendWithToken(
      async (token) => {
        seen.push(token);
        return new Response("{}", { status: seen.length === 1 ? 401 : 200 });
      },
      { session, client },
    );
    assert.equal(response.status, 200);
    assert.deepEqual(seen, ["tok-1", "tok-2"]);
    assert.equal(calls.length, 2);
  } finally {
    session.discard();
  }
});

test("a second 401 is returned instead of retrying again", async () => {
  const { session } = gateway(issue);
  let sent = 0;
  try {
    const response = await sendWithToken(
      async () => {
        sent += 1;
        return new Response("{}", { status: 401 });
      },
      {
        session,
        client,
      },
    );
    assert.equal(response.status, 401);
    assert.equal(sent, 2);
  } finally {
    session.discard();
  }
});

test("a pasted token is sent as it is and never renewed", async () => {
  let sent = 0;
  const response = await sendWithToken(
    async (token) => {
      sent += 1;
      assert.equal(token, "pasted");
      return new Response("{}", { status: 401 });
    },
    { pasted: "pasted" },
  );
  assert.equal(response.status, 401);
  assert.equal(sent, 1);
});

test("wrong credentials and a gateway without a token endpoint give distinct errors", async () => {
  for (const [status, pattern] of [
    [401, /rejected the client ID or client secret/],
    [404, /no token endpoint/],
  ]) {
    const { session } = gateway(() => json(status, { error: "x" }));
    await assert.rejects(session.token(client), (error) => {
      assert.ok(error instanceof TokenError);
      assert.equal(error.status, status);
      assert.match(error.message, pattern);
      return true;
    });
    session.discard();
  }
});

test("discarding drops the token and ignores a fetch still in flight", async () => {
  let release;
  const { calls, session } = gateway((n) =>
    n === 1 ? new Promise((resolve) => (release = () => resolve(issue(1)))) : issue(n),
  );
  try {
    const first = session.token(client);
    session.discard();
    await new Promise((resolve) => setImmediate(resolve));
    release();
    await first;
    assert.equal(session.peek(), "");
    assert.equal(await session.token(client), "tok-2");
    assert.equal(calls.length, 2);
  } finally {
    session.discard();
  }
});

test("changing the client discards the old token", async () => {
  const { session } = gateway(issue);
  try {
    await session.token(client);
    assert.equal(await session.token({ ...client, clientSecret: "other" }), "tok-2");
  } finally {
    session.discard();
  }
});

test("a token is renewed before it expires without a request", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { calls, session } = gateway(issue);
  try {
    await session.token(client);
    t.mock.timers.tick(3_539_000);
    assert.equal(calls.length, 1);
    t.mock.timers.tick(2_000);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls.length, 2);
    assert.equal(session.peek(), "tok-2");
  } finally {
    session.discard();
  }
});

test("only the gateway URL and how you signed in are stored, never a credential", () => {
  const connection = { baseUrl: "http://gw:8000", localDemo: true, ownClient: false };
  const stored = serialiseConnection({ ...connection, clientSecret: localDemoClient.clientSecret });
  assert.deepEqual(JSON.parse(stored), connection);
  assert.deepEqual(parseConnection(stored, "x"), connection);
});

test("a first visit connects to the local demo, and to nothing that is not local", () => {
  const demo = (raw, fallback = "http://localhost:8000") => parseConnection(raw, fallback).localDemo;
  for (const raw of [null, "not json", "null", '{"baseUrl":"http://localhost:8000","localDemo":false}'])
    assert.equal(demo(raw), true, raw);
  assert.equal(demo('{"baseUrl":"https://gw.example.test","tenantKey":"k"}'), false);
  assert.equal(demo('{"baseUrl":"http://localhost.example.test","ownClient":false}'), false);
  assert.equal(demo('{"baseUrl":"http://localhost:8000","ownClient":true}'), false);
});

test("the gateway follows the console's port", () => {
  const at = (hostname, port) => defaultGateway({ hostname, port });
  assert.equal(at("localhost", "3007"), "http://localhost:8000");
  assert.equal(at("localhost", "3107"), "http://localhost:8100");
  assert.equal(at("localhost", "5173"), "http://localhost:8000");
  assert.equal(at("console.example.test", ""), "http://localhost:8000");
  // An address an earlier console assumed is corrected; one chosen since is kept.
  const base = (raw) => parseConnection(raw, "http://localhost:8100").baseUrl;
  assert.equal(base('{"baseUrl":"http://localhost:8000","localDemo":false}'), "http://localhost:8100");
  assert.equal(base('{"baseUrl":"http://localhost:8000","ownClient":false}'), "http://localhost:8000");
});

test("a session never writes to browser storage while signing in", async () => {
  const writes = [];
  globalThis.localStorage = { setItem: (...args) => writes.push(args), getItem: () => null };
  const { session } = gateway(issue);
  try {
    await session.token(client);
  } finally {
    session.discard();
    delete globalThis.localStorage;
  }
  assert.deepEqual(writes, []);
});

test("error text hides the client secret and the fetched token", () => {
  assert.equal(
    redactSecrets("bad local-dev-client-secret and tok-1", ["", "local-dev-client-secret", "tok-1"]),
    "bad [redacted] and [redacted]",
  );
});
