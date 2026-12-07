# 6 - Debug your APIs

Microsoft Learn equivalent tutorial: [Tutorial: Debug your APIs](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-api-inspector)

Request a trace and inspect the gateway response and policy steps.

## Request a trace

From the repo root:

```bash
export APIM_BASE=http://localhost:8000
TOKEN=$(curl -fsS -X POST "$APIM_BASE/apim/oauth2/v2.0/token" \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
```

The `TOKEN=` command signs in as the demo local client. The token lasts an hour. A `401` response means it has expired or the gateway restarted: run that command again to get a new one.

These commands assume `tutorial-api` and `tutorial-key` already exist. If not,
run steps 1 and 2 first or use `./docs/tutorials/apim-get-started/tutorial02.sh --setup`.

Azure API Management traces a call only when it carries a debug token for
that API; the old `Ocp-Apim-Trace` header is no longer supported. The simulator
works the same way.

Get a debug token for `tutorial-api`. It lasts up to an hour:

```bash
DEBUG_TOKEN=$(curl -fsS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"apiId":"tutorial-api","purposes":["tracing"],"credentialsExpireAfter":"PT1H"}' \
  "$APIM_BASE/apim/management/gateways/managed/listDebugCredentials" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')
```

Call the API with the token in `Apim-Debug-Authorization`:

```bash
curl -i \
  -H "Ocp-Apim-Subscription-Key: tutorial-key" \
  -H "Apim-Debug-Authorization: $DEBUG_TOKEN" \
  "$APIM_BASE/tutorial-api/health"
```

Copy the `Apim-Trace-Id` response header, then read the trace in the shape
Azure returns:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"traceId":"<trace-id>"}' \
  "$APIM_BASE/apim/management/gateways/managed/listTrace"
```

The reply has `serviceName`, `traceId` and `traceEntries`, with one list for
each policy section that ran (`inbound`, `backend`, `outbound`, `on-error`).
Each entry names its `source`, such as `set-header` or `request-forwarder`,
with a `timestamp`, the time `elapsed` and its `data`. Policies whose Azure trace
wording has not been recorded add no entry, so the list can be shorter than Azure's.

The simulator also keeps its own fuller view of the same call, with the
response status, upstream URL and every policy step:

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$APIM_BASE/apim/trace/<trace-id>"
```

You can also browse recent traces:

```bash
curl -sS -H "Authorization: Bearer $TOKEN" \
  "$APIM_BASE/apim/management/traces"
```

A token for another API, or an expired one, does not change the gateway's
answer. The response carries `Apim-Debug-Authorization-WrongAPI` or
`Apim-Debug-Authorization-Expired` instead of a trace ID. Debug tokens are held
in memory, last at most an hour, and are removed before the call reaches the backend.

## Run the scripted exercise

To set up and verify the exercise with a script, run:

```bash
./docs/tutorials/apim-get-started/tutorial06.sh --setup
./docs/tutorials/apim-get-started/tutorial06.sh --verify
```

Setup gets a debug token and sends a traced health request. Verification checks the stored trace for
an HTTP 200 response and the upstream URL `http://mock-backend:8080/api/health`.

## Tracing without a token

A local config can set `trace_allow_unauthenticated` to trace any call that
sends `x-apim-trace: true` and to serve `/apim/trace/<trace-id>` without
sign-in. It is off by default and has no Azure equivalent, so use it only for
throwaway local stacks.
