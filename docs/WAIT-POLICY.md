# The `wait` policy

`wait` runs the policies inside it at the same time, then carries on. Use it to
make several `send-request` calls in parallel instead of one after another.

The simulator follows what a live API Management gateway did when it was
tested on 2026-12-12 and 2026-12-15, **not** Microsoft's
[wait policy page](https://learn.microsoft.com/en-us/azure/api-management/wait-policy)
where the two disagree. The differences are listed first, because a policy
written from Microsoft's page alone can be refused or behave differently.

## Where a live APIM differs from Microsoft's documentation

| Microsoft's page says | A live gateway did (2026-12-12) | The simulator |
| --- | --- | --- |
| `for` is optional and defaults to `all` | Refuses a `wait` without `for` at save: `Error in element 'wait': The required attribute 'for' is missing.` | Refuses it the same way |
| A `wait` may contain `send-request`, `cache-lookup-value` and `choose` | Also accepts `forward-request`, `cache-store-value`, `authentication-managed-identity` and `authentication-token` | Accepts all seven; `authentication-token` is refused as unsupported because the simulator does not implement it |
| A `retry` may not contain a `wait` | Saves the policy, then fails every request that reaches the `wait`: 500, `context.LastError` Source `wait`, Reason `GatewayFailure`, Message `The method or operation is not implemented.` | Saves it and fails the same way |
| (Not mentioned) `return-response` inside a `choose` inside a `wait` | The `return-response` is ignored: the request carries on to the next policy or the backend | Ignores it the same way |

## What to expect

With `for="all"`:

- All the children start together. Two `send-request` calls of 0.3 s and 1.5 s
  take about 1.5 s.
- A child that fails, such as a `send-request` that times out, fails the
  request only once every child has finished.

With `for="any"`:

- The gateway carries on as soon as the first child finishes and abandons the
  others. Their `response-variable-name` variables are never set.
- A child that finishes straight away ends the wait at once: a `choose` whose
  conditions are all false, a `cache-lookup-value`, or a `return-response`
  (which is then ignored). The other children may not be sent at all.
- The first child to finish decides, whatever the others do later. If it
  succeeded, a sibling that times out afterwards changes nothing, even while
  later policies still run.
- If the first child to finish failed, the request fails. With
  `ignore-error="true"`, a timed-out `send-request` finishes the wait with its
  variable set to null.

Anywhere:

- `for` is case-sensitive: `All` and `ANY` are refused at save. It may be a
  policy expression, such as `for="@("any")"`; one that gives anything but
  `all` or `any` fails the request with 500, `context.LastError` Source `wait`,
  Reason `ExpressionValueValidationFailure`.
- `wait` is allowed in inbound, backend, outbound and on-error, and inside
  `choose`. It may not contain another `wait`, nor `set-header`,
  `set-variable`, `return-response`, `limit-concurrency` or any other element
  outside the seven above. Each refusal names the allowed elements as Azure
  does.
- `forward-request` inside a `wait` is accepted only in the backend section, as
  `forward-request` is anywhere. `wait` alone counts as the backend section's
  one policy. The backend is called at the same time as the other children.
  With `for="any"`, if another child finishes first the backend call is
  dropped and the caller gets an empty `200`, after the outbound policies.
- If the caller disconnects, every child ends at once and its connection is
  closed, with `all` and `any` alike. The same happens to a `send-request` or
  `forward-request` outside a `wait`.

## Not reproduced

- When two children finish together, either may count as first on a live
  gateway: over 30 calls the order in the policy did not decide it. In the
  simulator, two that finish in the same event-loop turn are ordered as they
  finished in that turn, usually their order in the policy. Do not rely on it.
- A `forward-request` in a `wait` is not answered from the simulator's own
  gateway cache (`cache_enabled`), which Azure does not have.
- With `for="any"`, once the first child has finished no other child sets or
  removes a variable. A variable a child set before that, such as a
  `set-variable` early in a `choose`, stays set. A `wait` inside a `choose`
  follows its own `for`, and also sets nothing once an outer `for="any"` wait
  has gone on without it. Headers, bodies and cache entries that an abandoned
  child changes in that window are not held back.

The recordings are replayed by `tests/test_live_apim_wait.py` from
`tests/fixtures/azure_wait_2026-12-12.json`, and by
`tests/test_live_apim_timing.py` from
`tests/fixtures/azure_timing_2026-12-15.json`.
