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

## To record next

No live service was available on 2026-12-12. Record these when one is
provisioned again, then replace the matching "not recorded" note with what
the gateway did and add a replay test. Take each one off this list as it is
recorded.

The recorder keeps only the finished reply and what the backend received, so
three of these need more than it does today:

- chunk timing: a client that notes when each part of a reply arrives;
- a slow backend: one that sends a reply in parts with a pause between them,
  and can hold a reply until told to finish;
- an HTTPS backend that accepts HTTP/2 and reports the protocol of each call.

| What to send | What to record | Settles |
|---|---|---|
| `wait for="any"` around two `send-request` calls: the first answers 200 at once, the second fails a moment later (a `timeout` of 1 against a backend that holds its reply). Repeat with the two declared in the other order. | Whether the request carries on or fails, and which `response-variable-name` variables are set. | The first two `for="any"` notes in [the wait policy's "Not reproduced" list](../../../docs/WAIT-POLICY.md), and `tests/test_wait_cancellation.py`, which holds the simulator's rule that the first child to finish decides. |
| `wait for="any"` around two `send-request` calls to backends that both answer at once, in both orders, several times each. | Which child's variable is set, whether the other is ever set, and whether the backend received both calls every time. | The same list: which child counts as first when two finish together. |
| `wait for="any"` and `for="all"` around two calls to a backend that holds its reply; the caller disconnects after one second. | When the backend sees each connection close, and whether it closes at all before the reply is released. | The last note in that list: the simulator cancels every child when the request is cancelled. |
| A `wait for="any"` whose `forward-request` is slower than its `send-request`, and `for="All"` and `for="ANY"`. | The reply and the variables; whether the policy saves. | The two older notes in that list. |
| `forward-request` with `buffer-response` unset, `"true"` and `"false"`, to a slow backend sending 64 KB in 4 KB parts half a second apart; then the same with a `text/event-stream` reply. | When each part reaches the caller and how large it is, with the `Transfer-Encoding` and `Content-Length` of the reply. | The `forward-request` row of [the capability matrix](../../../docs/CAPABILITY-MATRIX.md): the simulator reads a buffered reply whole before sending any of it, where Learn describes 8 KB buffering. |
| `forward-request http-version="2"` and `"2or1"` to the HTTPS backend, and `"1"` for comparison. | The protocol the backend saw. | The same row: the simulator validates `http-version` and does not apply it. |
| `forward-request continue-timeout="2"` with a caller sending `Expect: 100-continue` and a body, to a backend that waits five seconds before answering the headers. | Whether the backend receives `Expect`, when it receives the body, and the reply. | The same row: `continue-timeout` is accepted and not applied. |
| HEAD to a backend that answers 304 with `Content-Type`, and 204 with `Content-Encoding`; HEAD to an operation whose policy returns 204 with `Content-Type` through `return-response`. | The reply headers. | How far the recorded exception goes: a backend's 204 to a HEAD kept its `Content-Type`, and the simulator keeps it in that case only. |
| The twelve `fwd` calls marked "recording artefact" in `KNOWN` in `tests/test_live_apim_batch2.py` (ten gzip bodies, `rr6` and `size0 with ct`), with a backend that decodes the base64 body and a `send-request` that carries `X-Mark`. | The same fields as the rest of that recording. | Twelve of the 23 calls that replay cannot compare today. |
| Every placement in `placement.jsonl` again at product scope and at workspace scope. This needs a subscription that accepts product policies and a tier with workspaces. | The same fields as `placement.jsonl`. | The note above that product and workspace scopes are missing, and the workspace order in [the workspaces guide](../../../docs/WORKSPACES.md). |
