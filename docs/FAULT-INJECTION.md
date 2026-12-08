# Backend fault and latency injection

Make a backend fail or slow down on demand, so a test can exercise a `retry` policy, a backend pool's circuit breaker, an `on-error` section or a client's own back-off without a misbehaving backend to hand. This is a simulator feature: Azure API Management has no equivalent.

Rules live in the gateway process. They are not written to the config file, and a restart or [a reset](LOCAL-LIFECYCLE.md#reset-without-a-restart) removes them.

## Before you start

The management API must be enabled (`control_plane.enabled`) and you need a bearer token. Reading rules needs the `reader` role or above; setting and clearing them needs `operator` or `contributor`, service-wide. Per-API grants are not enough, because a rule can affect every API.

```bash
export APIM_BASE_URL=http://localhost:8000
export APIM_BEARER_TOKEN=<token>
```

## Set rules

`PUT /apim/management/faults` replaces the whole rule set and returns it:

```bash
curl -sS -X PUT "$APIM_BASE_URL/apim/management/faults" \
  -H "Authorization: Bearer $APIM_BEARER_TOKEN" -H "Content-Type: application/json" \
  -d '{
    "seed": 42,
    "rules": [
      {"name": "slow-orders", "api": "orders", "latency_ms": 200},
      {"name": "throttle-twice", "backend": "primary", "times": 2,
       "fault": {"type": "status", "status": 429, "retry_after_seconds": 5, "body": "{\"error\":\"busy\"}"}},
      {"name": "flaky", "probability": 0.1, "fault": {"type": "connection_error"}}
    ]
  }'
```

| Field | Required | Meaning |
| --- | --- | --- |
| `seed` | No | Integer that seeds the generator deciding `probability`, so a run can be repeated. `null` or omitted: not repeatable |
| `rules` | Yes | The rules, tried in order. At most 100. `[]` clears them |
| `rules[].name` | Yes | Unique within the set |
| `rules[].backend` | No | Backend ID. Matches the backend the call is going to, or the pool that backend was picked from. Omitted: any backend, including a route with no named backend |
| `rules[].api` | No | API ID. Omitted: any API |
| `rules[].probability` | No | 0 to 1, default 1 |
| `rules[].times` | No | Positive integer. The rule stops firing after this many hits |
| `rules[].latency_ms` | No | Non-negative integer. Wait this long before the backend call |
| `rules[].fault` | No | One of the faults below |

A rule needs `latency_ms`, `fault` or both. Unknown fields, wrong types (`"200"` for `200`) and out-of-range values are rejected with 422 and the rules already in place stay as they were. A selector that names no existing backend or API is accepted and never matches; check `fired` when a rule seems to do nothing.

| `fault` | The gateway behaves as if |
| --- | --- |
| `{"type": "status", "status": 400-599, "retry_after_seconds": <int>, "body": "<text>"}` | The backend answered with that status. `retry_after_seconds` adds a `Retry-After` header. `body` is optional; it is sent as `application/json` when it parses as JSON, else as `text/plain` |
| `{"type": "connection_error"}` | The backend could not be reached |
| `{"type": "timeout"}` | The backend call timed out. The failure is immediate: add `latency_ms` if the test needs the wait as well |

## What a request sees

The gateway consults the rules each time it is about to call a backend, including each gateway retry (`proxy_max_attempts`) and each repeat of a `<retry>` around `forward-request`. The real backend is not called when a fault fires.

- Rules are tried in order. A rule fires when its selectors match, `times` is not used up and the probability draw succeeds.
- A latency-only rule that fires adds its delay and the next rule is tried.
- The first rule that fires with a fault ends the walk. Faults never stack, and later rules are neither drawn nor counted for that call.
- A `status` fault is a backend response. Outbound policies run on it, `context.Response.StatusCode` holds it, `proxy_retry_statuses` and a pool's circuit breaker count it, and the caller gets the status, `Retry-After` and body, not the gateway's own error envelope.
- `connection_error` and `timeout` take the path of a backend that is really down: `on-error` runs with `context.LastError.Reason` set to `BackendConnectionFailure` or `Timeout`, and without an `on-error` response the caller gets `500 Internal server error`.
- Latency that reaches the forward timeout (300 seconds unless `forward-request timeout` says otherwise) becomes a timeout after waiting that long.

With no rules set, a request pays for one check per backend call.

## Read and clear rules

```bash
curl -sS "$APIM_BASE_URL/apim/management/faults" -H "Authorization: Bearer $APIM_BEARER_TOKEN"
```

`GET` returns `seed` and `rules`, each rule with every field and a `fired` count. The response can be sent back to `PUT` unchanged; `fired` is ignored and starts again at 0, and the generator restarts from the seed.

```bash
curl -sS -X DELETE "$APIM_BASE_URL/apim/management/faults" -H "Authorization: Bearer $APIM_BEARER_TOKEN"
```

`DELETE` removes every rule and answers `{"deleted": true, "rules": <how many>}`.

The CLI has the same calls: `uv run apimsim faults`, `uv run apimsim set-faults --file rules.json` and `uv run apimsim clear-faults`.

## See what was injected

A traced request (see [the request trace](API-CLIENT-GUIDE.md)) carries an `injected_faults` list in `/apim/trace/{id}`, one entry per backend call a rule changed:

```json
{"attempt": 1, "backend_id": "primary", "rules": ["throttle-twice"], "latency_ms": 0, "fault": "status", "status": 429}
```

The key is absent when nothing was injected. Azure's `listTrace` shape has no such entry, so `listTrace` output does not mark them.

## Reproducible probability

With a `seed`, the same rule set and the same sequence of backend calls give the same outcomes. Only rules with a probability strictly between 0 and 1 draw from the generator, and only when their selectors match and `times` is not used up, so adding an always-on rule does not shift the others. Requests running concurrently reach the generator in arrival order, which a test does not control: send requests one at a time when the exact sequence matters.

## Limits

- Rules are per process. Behind several gateway instances, set them on each one.
- Only the gateway's call to an API's backend is affected. `send-request`, `send-one-way-request`, resolvers, token and JWKS fetches are not.
- A self-hosted gateway refuses every management write, these included.
- Cache policies are separate: `cache-store-value` still writes at once and adds no delay.
