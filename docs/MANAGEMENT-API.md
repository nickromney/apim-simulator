# Management API, CLI and agent access

Get a token, call the management API from curl or the `apimsim` command line,
review a policy change before applying it, and give an agent access to only the
APIs it needs. Run commands from the repository root with the simulator
running (`make up`).

The operator console uses the same management API: open
<http://localhost:8000/apim/console/> after `make up`. It connects to the local
demo by itself. To sign in as another client, choose **Sign out** and enter its
Client ID and Client secret. The console supports API and operation authoring,
bounded OpenAPI import, scoped policy editing and effective-policy inspection,
and metadata-driven request testing with traces. See the
[operator workflow](OPERATOR-CONSOLE.md) and the
[fidelity contracts](FIDELITY-CONTRACTS.md) for supported behaviour and limits.

## Management access

The management API is available when the loaded config enables `control_plane`.
With no config file, setting `APIM_CLIENT_ID` and `APIM_CLIENT_SECRET` turns it
on with a contributor client. When management is off, its paths return `404`.

Among the shipped configs, these enable it:

- [examples/basic.json](../examples/basic.json)
- [examples/mcp/http.json](../examples/mcp/http.json)
- [examples/migrating-from-aws-api-gateway/apim.http-api.json](../examples/migrating-from-aws-api-gateway/apim.http-api.json)
- [examples/oidc/keycloak.json](../examples/oidc/keycloak.json)

These leave it off:

- the `apim.*.json` files under [examples/hello-api/](../examples/hello-api/)
- [examples/todo-app/apim.json](../examples/todo-app/apim.json)

## Get a token

Management calls need `Authorization: Bearer <token>`. Request a token from the
simulator's stand-in for Entra ID's client-credentials flow. The shipped configs
define the client `local-dev-client` with the secret `local-dev-client-secret`.

```bash
TOKEN=$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token \
  -d grant_type=client_credentials \
  -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:8000/apim/management/status
```

The second call returns the management status as JSON. The token response holds
`token_type`, `expires_in` and `access_token`. A token lasts an hour by default
(`control_plane.token_lifetime_seconds`). A missing or invalid token returns
`401`; a token whose role is too low returns `403`. A `401` on a token that
worked earlier means it expired or the gateway restarted: request a new one. To
keep tokens valid across restarts, set `APIM_CONTROL_PLANE_SIGNING_KEY` (at
least 32 bytes) in the gateway environment.

## Local clients and roles

Define who may sign in under `control_plane.local_clients`. Each client has a
secret, service-wide `roles` (`reader`, `operator`, `contributor` or
`content-editor`) and optional `grants` scoped to APIs or a workspace:

```json
{"control_plane": {"enabled": true, "local_clients": {
  "local-dev-client": {"secret": "local-dev-client-secret", "roles": ["contributor"], "grants": []}
}}}
```

For signed tokens and the other credential options, see the
[security lab](../examples/apim-security/README.md).

## The apimsim command line

`apimsim` is a thin HTTP client for the management API: it sends requests and
pretty-prints the JSON. `uv run` installs it into the project's virtualenv.
Point it at a running simulator with `--base-url`/`APIM_BASE_URL` and either
`--client-id`/`APIM_CLIENT_ID` with `--client-secret`/`APIM_CLIENT_SECRET` (the
CLI requests a token for you) or `--bearer-token`/`APIM_BEARER_TOKEN`:

```bash
export APIM_CLIENT_ID=local-dev-client APIM_CLIENT_SECRET=local-dev-client-secret
uv run apimsim apis
uv run apimsim api default
uv run apimsim replay /api/health
uv run apimsim trace <trace_id>
```

It also covers authoring: importing an OpenAPI document, editing policy XML,
and deleting resources (destructive commands require `--yes`):

```bash
uv run apimsim import-openapi weather --file openapi.json
uv run apimsim set-policy api weather --file policy.xml
uv run apimsim delete-api weather --yes
```

Inspect commands and proposed requests without contacting the gateway:

```bash
uv run apimsim commands
uv run apimsim inspect
uv run apimsim --dry-run set-policy api weather --file policy.xml
uv run apimsim policy --effective api weather
```

`inspect` collects bounded read-only metadata and preserves partial failures in
a non-atomic JSON report. Preview includes the supplied body; keep sensitive
payloads in local artifacts. It checks request construction, while the gateway
validates authorization and policy semantics. Replay can cause backend and
runtime side effects. See the [agent operating model](AGENT-SYSTEM.md) for the
complete verification loop. Run `uv run apimsim --help` for the full command
list.

### Promote an API between stacks

[Practice APIOps locally](APIOPS.md) walks through extracting an API's OpenAPI
definition, API policy and operation policies. Review the artifact in Git,
validate it against the target with `plan-api`, then publish it with `apply-api`
and the target's ETag.

- `extract-product`, `plan-product` and `apply-product` promote a product with
  its member APIs, with target-specific backend URLs and named values in a
  separate override file:
  [Promote a product and its APIs](APIOPS.md#promote-a-product-and-its-apis).
- `extract-service`, `plan-service` and `apply-service` promote multiple
  products, APIs and shared policy fragments in one update:
  [Promote a service](APIOPS.md#promote-a-service).
- The previous Git artifact works as a baseline to identify deletions and prune
  them explicitly:
  [Check drift and prune removed resources](APIOPS.md#check-drift-and-prune-removed-resources).

## Review and apply an API policy

Connect to a running gateway and choose an existing API. Save your proposed XML
in `policy.xml`. An API reader can plan the change. Use a contributor credential
for that API when you apply it.

```bash
uv run apimsim plan-policy orders --file policy.xml
```

The gateway validates the XML and returns a unified `diff` against the current
authored policy. Review the diff and set `POLICY_ETAG` to the returned `etag`
value, including its double quotes. Apply the same reviewed file.

```bash
uv run apimsim apply-policy orders --file policy.xml --if-match "$POLICY_ETAG"
uv run apimsim policy api orders
```

If someone changed the policy after you planned it, apply returns HTTP 412 and
preserves their edit. Run `plan-policy` again and review the new diff before
retrying. After a successful apply, call the API to verify the behaviour.

## Give an agent access to selected APIs

Enable `control_plane.enabled` in your gateway configuration and give each agent
its own entry under `control_plane.local_clients`, with an empty `roles` list and
a grant for the APIs it may use. Use `reader` to inspect APIs or `contributor`
to edit them. A review agent can use this grant to inspect `orders`.

```json
{"control_plane": {"enabled": true, "local_clients": {
  "review-agent": {"secret": "<a secret for this agent>", "roles": [],
                   "grants": [{"role": "reader", "api_ids": ["orders"]}]}
}}}
```

Set `APIM_CLIENT_ID` and `APIM_CLIENT_SECRET` to that client's values in the
agent's environment and `APIM_BASE_URL` to your gateway address. The CLI
requests a token for you. Run these commands with that identity.

```bash
uv run apimsim apis
uv run apimsim api orders
uv run apimsim policy api orders
```

`apis` returns only APIs covered by the token's grants. A grant with no matching
APIs returns an empty list. With the reader grant above, an edit to `orders`
returns HTTP 403. With a contributor grant for `orders`, the same edit can
succeed, and an edit to another API returns HTTP 403.

Creating an API version requires write access to the source and destination API
IDs. Creating a version set requires service-wide write access.

The CLI also accepts `--bearer-token` (`APIM_BEARER_TOKEN`) for a token you
already hold. Set one kind of credential per agent process. An explicit
credential flag selects that credential for the command. For signed tokens, see
[local signed-token setup](../examples/apim-security/README.md).

## Trace a call from a terminal

As on Azure, the gateway traces a call only when it carries a debug token for
that API. Sign in as the demo local client, then ask for a token; it lasts up
to an hour:

```bash
TOKEN=$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

DEBUG_TOKEN=$(curl -fsS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"apiId":"default","purposes":["tracing"]}' \
  http://localhost:8000/apim/management/gateways/managed/listDebugCredentials |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')
```

Use the ID of the API you want to trace in place of `default`. Send the call
with the token:

```bash
curl -i \
  -H "Apim-Debug-Authorization: $DEBUG_TOKEN" \
  http://localhost:8000/api/echo
```

Read the `Apim-Trace-Id` response header, then inspect:

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/apim/trace/<trace-id>
```

`POST /apim/management/gateways/managed/listTrace` with `{"traceId":"<trace-id>"}`
returns the same trace in Azure's shape. Calls sent from the operator console's
**Test** tab are traced without any of this.
