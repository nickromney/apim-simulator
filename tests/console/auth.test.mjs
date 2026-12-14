import assert from "node:assert/strict";
import test from "node:test";

import { fetchToken, Session, TOKEN_PATH, TokenError } from "../../app/console/auth.js";

const client = { clientId: "client", clientSecret: "secret" };
const answer = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body });

test("a token request posts the client's ID and secret to the token endpoint", async () => {
  const calls = [];
  const token = await fetchToken(client, async (input, init) => {
    calls.push([input, init.method, String(init.body)]);
    return answer(200, { access_token: "t1" });
  });
  assert.equal(token, "t1");
  assert.deepEqual(calls, [
    [TOKEN_PATH, "POST", "grant_type=client_credentials&client_id=client&client_secret=secret"],
  ]);
});

test("each refusal says what to do about it", async () => {
  const refusal = (status) => fetchToken(client, async () => answer(status, {}));
  await assert.rejects(refusal(401), (error) => error instanceof TokenError && /rejected/.test(error.message));
  await assert.rejects(refusal(404), /no token endpoint/);
  await assert.rejects(refusal(500), /status 500/);
  await assert.rejects(fetchToken(client, async () => answer(200, {})), /no access token/);
  await assert.rejects(fetchToken({ clientId: " ", clientSecret: "" }, async () => answer(200, {})), /Enter a client ID/);
  await assert.rejects(
    fetchToken(client, async () => {
      throw new Error("offline");
    }),
    /Cannot reach the gateway/,
  );
});

test("a session holds one token, and callers waiting together share one fetch", async () => {
  let fetches = 0;
  const session = new Session(async () => {
    fetches += 1;
    return answer(200, { access_token: `t${fetches}` });
  });
  session.client = client;
  assert.deepEqual(await Promise.all([session.token(), session.token()]), ["t1", "t1"]);
  assert.equal(await session.token(), "t1");
  assert.equal(fetches, 1);
});

test("a refused token is replaced once, and signing out forgets it", async () => {
  let fetches = 0;
  const session = new Session(async () => {
    fetches += 1;
    return answer(200, { access_token: `t${fetches}` });
  });
  assert.equal(await session.signIn(client), "t1");
  assert.equal(await session.token("t1"), "t2");
  assert.equal(await session.token("t1"), "t2");
  session.signOut();
  await assert.rejects(session.token(), /Sign in/);
});
