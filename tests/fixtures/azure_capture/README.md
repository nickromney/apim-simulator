# What a live APIM did

Recorded from a live API Management service on 2026-12-05 with
`examples/apim-policies/capture.py`, so the simulator can be matched to it
without the service. Deployment identifiers are replaced: the service is
`apim-example`, the backend is `192.0.2.10:8080` and the gateway's own address
is `192.0.2.20`. Each `apim-trace-id` is `<trace-id>`.

The JWTs were test tokens signed with the policy lab's local key. Each is
stored as `<jwt claim=value ...>`, its claims in order, and the test signs it
again to get the same token; `<jwt tampered ...>` had the last four characters
of its signature replaced with `AAAA`.

## `traces.jsonl`

One JSON object per line.

- `kind: "saved"`: the operation policy for a scenario (`xml`) and whether the
  service accepted it (`status`, or `refusal` with Azure's error).
- `kind: "call"`: one gateway call for a scenario, with the request, the
  response (`status`, `reason`, `headers`, `body`) and the `listTrace` reply
  (`trace`). `dump: true` repeats the call with `X-Dump: 1`, which makes the
  API's on-error section return `context.LastError` as the body; `dump: false`
  is the service's own reply.

The scenarios cover each policy element the simulator implements, the ways each
one refuses a request, expressions that throw, backends that refuse, time out
or do not resolve, and requests that match no operation or API.

## `placement.jsonl`

One line per attempt to save an element at a scope and in a section.

- `scope` is `api`, `operation` or `global`; `section` is where it was placed.
- `twice: true` saved the element twice in one section.
- `alone: true` saved it as the only policy in the backend section. Lines for
  the backend section without `alone` put it after `<base />`, which Azure
  refuses for every element, so read the `alone` lines instead.
- `element: "cache-lookup+cache-store"` saved the pair together, as Azure
  requires.

Some snippets hold more than one element (`retry` wraps `forward-request`, and
`set-header`, `set-variable`, `set-query-parameter`, `send-request` and
`cache-store-value` hold several statements), so their backend-section and
`twice` lines show the refusal for the combination.

Product and workspace scopes are missing: the subscription refused product
policies and the tier has no workspaces. `log-to-eventhub` and
`authentication-certificate` were refused for a missing logger and certificate
before any scope or section check.

## Later recordings

Two files beside this folder were recorded from a live service on 2026-12-08,
with deployment identifiers replaced in the same way:

- `azure_gateway_2026-12-08.json`: gateway calls for CORS, `xml-to-json`,
  `json-to-xml`, circuit breakers and session affinity, replayed by
  `tests/test_live_apim_gateway.py`.
- `azure_openapi_import.json`: the operations stored for imported documents,
  replayed by `tests/test_live_apim_import.py`.

`azure_batch1_2026-12-11.json` was recorded on 2026-12-11 and is replayed by
`tests/test_live_apim_batch1.py`: `llm-token-limit` calls with their reply
headers and `Date`, bearer subscription keys (the keys are `<key>` and
`<wrong-key>`), value-cache steps within a request, `retry` around a backend
that cannot be reached, `json-to-xml` options and dates, `quota-by-key`
period ends, and the request size at which each bandwidth quota refused the
next call. A caller address of 9 characters is part of what bandwidth counts.

`azure_batch2_2026-12-11.json` was recorded on the same day and is replayed by
`tests/test_live_apim_batch2.py`. It holds three areas, each with its API and
operation policies and every call in order: what the caller sent, what it got,
and the request line, headers and body the backend received. `limits` covers
`rate-limit`, `rate-limit-by-key` and `quota-by-key` refusals, shared counters
and increment conditions; `idx` covers the `Source` named for a policy that
appears more than once in a section; `fwd` covers request and reply headers,
query strings, bodies, `set-method`, `set-status`, `return-response`,
`mock-response` with operation examples and `fail-on-error-status-code`. Echo
bodies from the mock backend are stored as `{"echo": true}`, because the
backend request is compared instead. The calls that still differ are listed in
the test's `KNOWN`, each with its reason.

Three more recordings from that day each have their own replay test:
`azure_cache_2026-12-11.json` (`tests/test_live_apim_cache.py`: response-cache
keys, reply headers, conditional requests and save refusals, replayed with the
clock at each call's `Date`), `azure_backends_2026-12-11.json`
(`tests/test_live_apim_backends.py`: pools, circuit breakers, credentials and
backend save refusals; resource IDs are cut to `/backends/<name>`) and
`azure_expressions_2026-12-11.json` (`tests/test_live_apim_expressions.py`:
policy expression values, .NET formatting and error messages, and expressions
refused at save).

`azure_timing_2026-12-15.json` was recorded with
`examples/apim-policies/capture_timing.py` against `capture_backend.py` and is
replayed by `tests/test_live_apim_timing.py`: `wait` races and
`forward-request` inside a `wait`, when each part of a slow reply arrived,
hang-ups by the caller and by the backend, `Expect`, `http-version`, and
replies without a body. Its hang-ups were made from inside the gateway's
network, because a tunnel adds about a second to a close. The twelve calls of
`azure_batch2_2026-12-11.json` marked `"rerecorded": "2026-12-15"` replace ones
the first recording's backend had spoiled.

`azure_health_2026-12-15.json` holds GET, HEAD and POST of the health path, `/`
and an unknown path on a gateway with no API at the root, replayed by
`tests/test_gateway_addresses.py`. Only GET of the health path is answered, with
an empty 200. The simulator differs in two ways: its start page answers GET `/`,
and its status lines carry the standard phrases.

`azure_schema_delete_2026-12-15.json` was recorded through the management API
and is replayed by `tests/test_live_schema_delete.py`: deletes of a schema,
backend or named value that a policy or fragment still uses, the order its
users are listed in, and an expression as a `schema-id`. The same service
refused `schema-id` on a `header` of `validate-headers` and on a `parameter` of
`validate-parameters` ("The 'schema-id' attribute is not declared."), as the
simulator does.

`azure_undeclared_attributes_2026-12-15.json` holds the refusal of an
undeclared attribute on 38 elements, and of four arrangements of one, replayed
by `tests/test_live_undeclared_attributes.py`. `quota` was refused for its scope
first. The simulator leaves out the line and column.

`azure_declared_attributes_2026-12-15.json` holds every attribute tried on each
policy element and the ones Azure did not declare, replayed by
`tests/test_live_declared_attributes.py`. `app/policy_attributes.py` is the list
it gave. `base`, `xsl-transform` and the `proxy` of a `send-request` took any
attribute.

`azure_cors_refusal_2026-12-16.json` holds calls from a browser page whose
subscription key is wrong or missing, replayed by `tests/test_live_cors_refusal.py`.
A `cors` policy at the top of inbound was applied before the key was checked,
wherever it stood among the other policies, so the `401` carries its headers and
an origin it does not list gets an empty 200. One inside a `choose` was not.

## To record next

Take each one off this list as it is recorded: replace the matching "not
recorded" note with what the gateway did and add a replay test.

| What to send | What to record | Settles |
|---|---|---|
| With a valid key, a `GET` from an allowed and an unlisted `Origin` to an API whose `cors` policy stands after a policy that answers, such as `return-response`. | The status, body and every `access-control-*` header. | Whether `cors` is applied first on every call or only ahead of the key check. The simulator runs the section in order once the key is accepted. |
| A key for another API, a key for a product without the API, a suspended, a cancelled and an expired key, and a good key in the header with a wrong one in the query and the reverse. | The status, message, `WWW-Authenticate` and `context.LastError`. | What each refusal says and which key wins. The simulator follows the documentation. |
| A call with no version, an unknown version and a known one to a header, a query and a path version set; then `;rev=` with the current, another and an unknown revision. | The status, body and `context.LastError`, and which API answered. | How a version or revision is chosen and refused. |
| A plain `http` call to an API that allows only `https`. | The status, body and any `Location`. | The refusal. Microsoft documents the setting but not the reply; the simulator answers its 404. |
| Queries to a synthetic GraphQL API: a good one, a syntax error, an unknown field, and a resolver whose backend fails. | The status and body of each. | The GraphQL error replies, none of which is recorded. |
| Every placement in `placement.jsonl` again at product scope (`capture.py product-placement`) and at workspace scope. Product scope needs a subscription whose Azure Policy allows `Microsoft.ApiManagement/service/products/policies`: on 2026-12-15 an allowlist refused all of them with `RequestDisallowedByPolicy`. Workspace scope needs a tier with workspaces, which Developer is not. | The same fields as `placement.jsonl`. | The note above that product and workspace scopes are missing, and the workspace order in [the workspaces guide](../../../docs/WORKSPACES.md). |
| In the portal, **Clone** on an API that has operations, an API policy, an operation policy, a product, a tag, a version set and a second revision; then **Clone** on one operation, if the portal offers it. Read both back through the management API. | What the portal asks for, the management calls it makes, and which of those parts the copy carries. | Whether the console gets a Clone action and what it copies. The console has none: a saved API or operation ID is read-only, and nothing copies one under a new ID. |
