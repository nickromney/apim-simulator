# The `wait` policy

`wait` runs the policies inside it at the same time, then carries on. Use it to
make several `send-request` calls in parallel instead of one after another.

The simulator follows what a live API Management gateway did when it was
tested on 2026-12-12, **not** Microsoft's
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
- If the first child to finish failed, the request fails. With
  `ignore-error="true"`, a timed-out `send-request` finishes the wait with its
  variable set to null.

Anywhere:

- `for` may be a policy expression, such as `for="@("any")"`.
- `wait` is allowed in inbound, backend, outbound and on-error, and inside
  `choose`. It may not contain another `wait`, nor `set-header`,
  `set-variable`, `return-response`, `limit-concurrency` or any other element
  outside the seven above. Each refusal names the allowed elements as Azure
  does.
- `forward-request` inside a `wait` is accepted only in the backend section, as
  `forward-request` is anywhere. `wait` alone counts as the backend section's
  one policy.

## Not reproduced

- In the simulator, a `forward-request` inside a `wait` is sent after the wait
  finishes rather than during it. The reply is the same; the request takes
  longer when the other children are slow. With `for="any"`, the
  `forward-request` always counts as finishing first.
- How a live gateway orders an `any` wait whose `forward-request` is slower
  than a `send-request` was not recorded.
- Whether `for` accepts other capitalisations, such as `All`, was not recorded;
  the simulator accepts only `all` and `any`.
- With `for="any"`, a first child that succeeds while a sibling fails before
  the gateway goes on was not recorded. The simulator judges the wait by the
  first child to finish only, so the request carries on.
- Which child counts as first when two finish at the same moment was not
  recorded. In the simulator, two children that finish in the same event-loop
  turn are ordered as they finished in that turn, which is usually their
  order in the policy; the first one decides the wait.
- With `for="any"`, the first child to finish decides the variables as well as
  the result: once it has finished, no other child sets or removes a variable,
  even one that finishes in the same event-loop turn or before the simulator
  goes on. This holds when the first child failed, so a failed wait leaves no
  abandoned child's variable set. A variable a child set before the first child
  finished, such as a `set-variable` early in a `choose`, stays set. A `wait`
  inside a `choose` follows its own `for`, and also sets nothing once an outer
  `for="any"` wait has gone on without it. Headers, bodies and cache entries
  that an abandoned child changes in that window are not held back.
- If the request is cancelled while a `wait` runs, for example because the
  client disconnects, the simulator cancels every child and waits for them to
  end before the request ends. None of their variables is set afterwards.

The recordings are replayed by `tests/test_live_apim_wait.py` from
`tests/fixtures/azure_wait_2026-12-12.json`.
