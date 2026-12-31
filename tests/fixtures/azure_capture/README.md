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

- `scope` is `api`, `operation`, `global` or `product` (recorded on 2026-12-17); `section` is where it was placed.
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

Workspace scope is missing: the tier has no workspaces. `log-to-eventhub` and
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

`azure_api_selection_2026-12-16.json` holds which key, version, revision and
scheme reached an API, what each refusal said, `cors` after another policy with a
valid key, and a GraphQL API with no resolvers. `tests/test_live_api_selection.py`
replays it. A scheme, version or revision that rules an API out is a 404 that runs
none of its policies.

`azure_products_2026-12-17.json` holds calls to APIs in closed and open products:
which key selects which product, the order its policies run in, its `cors` policy with
and without a preflight, a quota running out, and a refusal.
`tests/test_live_products.py` replays it. A key for another product was ignored when
the API was also in an open one, and a header set to an empty value was left out of
an on-error reply.

`azure_graphql_2026-12-17.json` holds queries to a GraphQL API whose fields have HTTP
resolvers, and what each resolver sent its backend. `tests/test_live_graphql.py`
replays it, byte for byte.

`azure_graphql_resolvers_2026-12-17.json` goes further: 1,394 calls to 36 APIs, and 160
saves of a resolver or its policy. It has each validation rule, the syntax errors,
every kind of value a backend can return, arguments, variables, introspection, request
bodies and content types, and what a resolver's policies can read.
`tests/test_live_graphql_resolvers.py` replays it. In the request bodies a resolver sent,
a new GUID is written `<guid>`.

`azure_subscription_keys_2026-12-17.json` holds each kind of key sent to an API in a
closed product, in both, and in an open one, and headers set to empty values.
`tests/test_live_subscription_keys.py` replays it.

`azure_context_members_2026-12-17.json` holds the members of `context` for six kinds of
caller, and the ones the service refused to save. `tests/test_live_context_members.py`
replays it.

`azure_header_values_2026-12-17.json` holds header values outside ASCII and with control
characters, set from an expression and written in a policy.
`tests/test_live_header_values.py` replays it.

`azure_header_characters_2026-12-18.json` holds 153 characters and values of whitespace,
each sent to the backend, to the caller and to a later policy (`expressions`), and what a
policy read back from a header it set or the caller sent, with commas and whitespace
(`read back`). The characters a value was sent as follow the best-fit table of .NET
Framework's Latin-1 encoder, now in `app/latin1_best_fit.py`.
`tests/test_live_header_values.py` replays it.

## To record next

Take each one off this list as it is recorded: replace the matching "not
recorded" note with what the gateway did and add a replay test.

| What to send | What to record | Settles |
|---|---|---|
| Every placement in `placement.jsonl` again at workspace scope. Needs a tier with workspaces, which Developer is not. | The same fields as `placement.jsonl`. | The note above that workspace scope is missing, and the workspace order in [the workspaces guide](../../../docs/WORKSPACES.md). |
| In the portal, **Clone** on an API that has operations, an API policy, an operation policy, a product, a tag, a version set and a second revision; then **Clone** on one operation, if the portal offers it. Read both back through the management API. | What the portal asks for, the management calls it makes, and which of those parts the copy carries. | Whether the console gets a Clone action and what it copies. The console has none: a saved API or operation ID is read-only, and nothing copies one under a new ID. |
| Save, then call, policies whose `set-body` is `@(context.Deployment.ToString())`, `@(context.Deployment.GetHashCode().ToString())`, `@(Convert.ToString(context.Deployment))` and `@(Convert.ToString(context.Deployment.Gateway))`, with on-error returning `context.LastError.Message`. | Whether each save is refused, and otherwise the text each call returns. | The fixtures lean towards Azure refusing both `context.Deployment.ToString()` and `GetHashCode()` at save: they are members of `System.Object` reached through an interface, and the same members read off an uncast variable (`context.Variables["t"].ToString()`) are refused with "Usage of member '' of type 'System.Object' is not supported within expressions" (`tests/test_live_apim_differences.py`). The simulator runs both instead. The full type name it prints, `Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.Deployment`, is inferred: the capture names the type only as plain `Deployment` ("Expression return type 'Deployment' is not allowed"), and the namespace is the one recorded for context.GraphQL's objects. `Gateway`'s text is not yet a .NET name. |
| Call a policy with two `set-variable` elements that each read `context.Request.Body.As<string>()` without `preserveContent`, and the same for `context.Response.Body` in outbound, sending `X-Dump: 1` so on-error returns `LastError`. | `LastError.Message` for the second read, and whether `context.Request.Body == null` is true after the first. | The NullReferenceException the simulator raises when a later expression reads a body an earlier one consumed. What is recorded is narrower: `body_str_twice` in `azure_expressions_2026-12-11.json` read the request body twice in one expression and got a 500 with the generic body; that call did not dump `LastError`, so the NullReferenceException message itself is the simulator's reading of it, not a capture. |
| Save a policy whose expression calls a member C# does not have on a context dictionary, such as `context.Variables.pop("v")`. | The save's error text. | The simulator refuses lower-case members at run time with "Unsupported expression member: pop"; Azure refuses at save with a compiler message that is not recorded. |
| Save policies whose expressions call `context.Variables.Remove("v")`, `context.Variables.Add("w", 1)`, `context.Request.Headers.Remove("x")`, `context.Request.Url.Query.Remove("q")` and `context.Request.MatchedParameters.Remove("id")`. | Each save's error text. | These are read-only dictionaries in C# (`IReadOnlyDictionary<string, …>`), which has no `Remove` or `Add`, so Azure should refuse them at save. The simulator runs them against its per-evaluation copy, which changes nothing a later policy sees; no fixture records the compiler's wording for a missing member on these types (only the indexer assignment message is recorded), so the behaviour is left as it is. |
| Over a raw socket, `GET /sim-fwd/hcg/echo?a=<raw bytes>` with the raw UTF-8 bytes `\xc3\xa9`, then with the lone byte `\xe9` (not UTF-8) and with `\xff\xfe`, on an operation that echoes `context.Request.Url.ToString()`, `context.Request.OriginalUrl.ToString()` and `context.Request.Url.Query.GetValueOrDefault("a","none")` into headers. | Status, the backend's request line, and the three values. | The simulator treats raw query bytes as if escaped (`%C3%A9`, `%E9`), from the forwarded line recorded for raw UTF-8 on 2026-12-11 (`fwd` call `plain unicode_raw`). What the expressions show for raw bytes, and whether a byte that is not UTF-8 is forwarded, refused with a 400 as a raw non-ASCII path is, or replaced, are not recorded. `tests/test_raw_query_bytes.py` holds the current choice. |
| Call an API whose inbound has two `rate-limit-by-key` policies with one key and different periods (`100` in `1` s, `2` in `60` s), then the same for `quota-by-key` (`300` and `86400` s), several times. | Which call is refused, and by which policy, with the shorter period first and then last. | The simulator lets each policy judge its own period, and keeps a call the first one counted when the second refuses it; what a live gateway does with the shared counter is not recorded. |
| Call an API whose inbound has two `llm-token-limit` policies with one key and one `token-quota-period`, and read the tokens left after each call. | Whether a call's tokens are taken once or twice. | Microsoft says a key has a single counter, updated at all scopes that use it, but not whether a call is added once. The simulator adds it for each policy. |
| Save policies with an element nothing declares: `<else />` in a `choose`, a second `<otherwise />`, `<valeu>` in a `validate-jwt` claim, `<values>` in `check-header`, an empty `<issuers />`, a `<check-header>` inside `<base>`, `<set-variable>`, `<set-url>` and `<include-fragment>`, a second `<inbound>`, and a section called `<inbounds>`. | Each save's error text. | The simulator refuses them all, and any child that a policy's published statement leaves out; the wording for a child is borrowed from the recorded `wait` refusal, and the wording for a section is its own. |
| Save a `cross-domain` with a child other than `cross-domain-policy`, and a `set-body` that holds XML. | Each save's error text, if any. | Microsoft's statements leave open what these take. The simulator's child check passes them over: `set-body` keeps only its text, and `cross-domain` takes one `cross-domain-policy`. |
| Call `validate-jwt` with `header-name="Authorization"`, no `require-scheme`, and `Authorization: Bearer <token>`; then with a required claim that is a JSON `true`, given as `true` and as `True`. | Whether each call passes, and `LastError`. | The simulator takes the scheme off, as Microsoft's Entra examples need, and compares the claim as `true`. |
| Call `validate-jwt` with an `openid-config` whose endpoint cannot be reached and no other key, and again with an inline key that signed the token and the token's issuer in `<issuers>`; then stop an endpoint that has been read, and call again after an hour. | Each status and `LastError`. | The simulator refuses the first call with 401, takes the second, and goes on using the keys it holds. Microsoft's page gives only how often the endpoint is asked. |
| Call `validate-jwt` with an inline key that signed the token, no `<issuers>`, and an `openid-config` whose endpoint cannot be reached; then add a second `openid-config` that can be read and names the token's issuer, before and after the first. | Each status and `LastError`. | The simulator refuses the first call with 401, as the issuer is not known, and takes the others. |
| Call `validate-jwt` with `require-signed-tokens="false"`, an `openid-config` that can be read and no `<issuers>`, sending an unsigned token whose `iss` is the endpoint's issuer and then one with another `iss`; repeat with `<issuers>`. | Each status and `LastError`. | Microsoft's page does not say how the issuer from `openid-config` applies to an unsigned token. The simulator applies `<issuers>` to every token, and the endpoint's issuer to signed ones. |
