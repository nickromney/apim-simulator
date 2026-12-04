# Gateway request overhead outside routing and policy

This report records six optimizations made on 4 December 2026, following
[the initial report](GATEWAY-PERFORMANCE.md) and
[the follow-up report](GATEWAY-PERFORMANCE-FOLLOWUP.md). The starting source
revision is `fdb65da`. Across the three benchmark workloads, throughput is
2.1 to 2.9 times the starting point and p95 latency is 50% to 71% lower.
Most of the gain comes from work every request paid before routing or policy
ran: two function middlewares and a scan of the management routers.

## Workload and measurements

The workloads are the passthrough, expressions and versioned-routes scenarios
of [the gateway benchmark](../scripts/benchmark_gateway.py), described in the
initial report. Versioned-routes runs through
[the varying-ID wrapper](../scripts/benchmark_varying_gateway.py) with 100
routes. Each process warms the gateway with 20 requests and measures 1,000.

Measurements use Python 3.13.18 on macOS 27.2.1 arm64. Hyperfine performs
three warmups and ten measured process runs per condition. Every comparison
alternates a frozen copy of the preceding source with the candidate in one
Hyperfine invocation, because separate sessions on this machine differed by
more than some of the levers. Tables give medians of the ten runs' metrics.
These measure simulator CPU work with an in-memory backend; they do not
establish Azure or remote backend performance. Raw per-run measurements are in
[the results file](gateway-performance-middleware-results.json).

## Combined result

Frozen `fdb65da` against `1974afa`, the last of the six commits:

| Scenario | Metric | Before | After |
| --- | --- | ---: | ---: |
| passthrough | Median p50 (ms) | 0.999 | 0.338 |
| passthrough | Median p95 (ms) | 1.215 | 0.355 |
| passthrough | Median p99 (ms) | 1.272 | 0.583 |
| passthrough | Median requests/s | 969.4 | 2,762.5 |
| passthrough | Median peak RSS (MiB) | 115.6 | 111.9 |
| expressions | Median p50 (ms) | 1.189 | 0.487 |
| expressions | Median p95 (ms) | 1.445 | 0.717 |
| expressions | Median p99 (ms) | 1.605 | 0.870 |
| expressions | Median requests/s | 798.5 | 1,783.8 |
| expressions | Median peak RSS (MiB) | 117.4 | 113.5 |
| versioned-routes | Median p50 (ms) | 1.063 | 0.485 |
| versioned-routes | Median p95 (ms) | 1.282 | 0.503 |
| versioned-routes | Median p99 (ms) | 1.330 | 0.755 |
| versioned-routes | Median requests/s | 920.1 | 1,952.7 |
| versioned-routes | Median peak RSS (MiB) | 116.9 | 113.3 |

## Opportunities

Each lever was chosen from a fresh profile and scored as impact times
confidence divided by effort; only scores of 2.0 or more were implemented.
Per-lever scores were not retained. The one recorded rejection, indexing the
versioned-route candidate scan, scored 1.5 and is described under
[Not pursued](#not-pursued).

## Lever 1 Skip management routers a gateway path cannot match

The application includes 17 routers holding 204 routes, nearly all under
`/apim/`, before the catch-all proxy route. Every gateway request asked each
router for a match first; that scan took about 130 µs. A router whose routes
all begin with a literal first segment now answers "no match" from the
request's first path segment. Routers with a parameter in first position,
the catch-all among them, keep the full check.

- Ordering preserved: routers are visited in the same order; a guarded router
  only declines requests it could not have matched.
- Tie-breaking unchanged: a path that a router can match still reaches it.
- Floating-point: N/A.
- RNG seeds: N/A.
- Golden outputs: both SHA-256 checks pass without fixture changes.

The first segments are read once, when the application is built. A route
added to a guarded router afterwards with a new first segment would be
skipped, so routes must be registered before the guard is installed.

| Scenario | Requests/s before | After |
| --- | ---: | ---: |
| passthrough | 952.3 | 1,065.8 |
| expressions | 787.0 | 867.5 |
| versioned-routes | 909.1 | 1,006.4 |

The scan for a gateway path fell to about 5 µs. A differential test asks every
top-level route about every registered path, with variants, four methods and
a root path, and requires the guarded answer to equal the unguarded one.
Breaking the guard deliberately makes it fail. Rollback is
`git revert bbcce78`.

## Lever 2 Index header and query lookups by lowered name

`MultiValueMap` found the stored spelling of a name by lowering every key on
each lookup. It now keeps a dict from lowered name to stored spelling,
maintained on set and delete.

- Ordering preserved: the primary dict and its insertion order are untouched.
- Tie-breaking unchanged: one stored spelling per lowered name, as before.
- Floating-point: N/A.
- RNG seeds: N/A.
- Golden outputs: both SHA-256 checks pass.

End to end the change is within noise (passthrough 1,015.8 to 1,015.8
requests/s, expressions 866.2 to 886.3, versioned-routes 1,019.6 to 1,002.5).
In isolation a lookup falls from 2.70 to 1.68 µs with 3 headers and from
22.95 to 8.18 µs with 20, so it is kept for requests with many headers. A
test runs 40 seeded random operation sequences against a scanning reference
map; removing the delete upkeep makes it fail. Rollback is
`git revert d10227b`.

## Lever 3 Self-hosted write check as plain ASGI

The check that refuses configuration writes on a self-hosted gateway was an
`@app.middleware("http")` function installed on every gateway. Starlette's
wrapper for such functions runs the rest of the application in a second task
behind a memory stream, on every request. The check is now a plain ASGI class
at the same position in the stack, added only when the gateway is self-hosted.

- Ordering preserved: same position in the middleware stack.
- Tie-breaking unchanged: same methods, same paths, same 405 body.
- Floating-point: N/A.
- RNG seeds: N/A.
- Golden outputs: both SHA-256 checks pass.

| Scenario | Requests/s before | After |
| --- | ---: | ---: |
| passthrough | 1,064.4 | 1,452.4 |
| expressions | 874.4 | 1,077.7 |
| versioned-routes | 1,003.4 | 1,216.4 |

Rollback is `git revert 9dd36d8`.

## Lever 4 Request observation as plain ASGI

Request metrics, the access log, the monitoring record and the correlation
and debug response headers came from a second `@app.middleware("http")`
function, with the same per-request cost. A plain ASGI class now wraps `send`,
observes on the first `http.response.start` message and adds its headers to
that message. If the application raises before a response starts, or returns
without one, it records a 500 and re-raises.

- Ordering preserved: observation still happens when the response starts, not
  when the body ends; log, metric and monitoring record keep their order.
- Tie-breaking unchanged: an existing `x-correlation-id` still wins.
- Floating-point: `duration_ms` is still measured to response start.
- RNG seeds: generated correlation IDs come from the same call.
- Golden outputs: both SHA-256 checks pass.

Two things differ below the level of responses and records. Handlers now read
the server's `receive` channel directly rather than Starlette's wrapper, and
response body messages pass straight through instead of being re-streamed.
Three client disconnects were compared between the two versions over raw
ASGI: while the request body arrives, during a streamed response reported on
`receive`, and during one reported by a failing `send`. Records, log lines,
the point at which the stream stops and whether the upstream is closed all
match. One thing differs: a failing `send` now reaches the server as
Starlette's `ClientDisconnect` where the function middleware let the
`OSError` through. `tests/test_client_disconnect.py` pins all three.

| Scenario | Requests/s before | After |
| --- | ---: | ---: |
| passthrough | 1,373.9 | 2,624.3 |
| expressions | 1,105.5 | 1,735.2 |
| versioned-routes | 1,232.0 | 1,798.4 |

A 21-request corpus was run through the preceding and current application in
separate processes, with simulator response headers off and on. It includes
an unhandled backend exception, 404s, 405s, a preflight and debug headers.
Responses, log records and monitoring records are identical once the random
activity ID is masked and `PYTHONHASHSEED` is fixed. Eight unit tests drive
the class with small ASGI applications. Rollback is `git revert fcc8e58`.

## Lever 5 Cache operation URL template parsing

With the middleware gone, the versioned-routes profile showed each candidate
operation re-splitting its URL template into path and query pairs and
re-parsing each `{parameter}` segment. Both helpers are pure functions of the
template string and are now cached at 1,024 entries each, returning tuples.

- Ordering preserved: query pairs keep template order.
- Tie-breaking unchanged: matching and precedence are untouched.
- Floating-point: N/A.
- RNG seeds: N/A.
- Golden outputs: both SHA-256 checks pass.

The template string is the key, so a live edit to an operation selects a new
entry. Versioned-routes rises from 1,823.8 to 1,966.0 requests/s; the other
two workloads are unchanged. A test compares cached and uncached results
across eviction and after a template changes. Rollback is
`git revert d0f2726`.

## Lever 6 Split the request URL once across expression contexts

Each expression context re-ran `urlsplit` and `parse_qs` on the same request
URL. The split is now a cached pure function of the URL string that returns
immutable values. Every parse still builds its own query map, so one
expression cannot change what another reads.

- Ordering preserved: query names and repeated values keep URL order.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A.
- RNG seeds: N/A.
- Golden outputs: both SHA-256 checks pass.

The expressions workload rises from 1,776.3 to 1,816.9 requests/s, about 2%
and close to the noise; the others are unchanged. A test compares the cached
parse with an uncached reference across eviction and invalid ports, and
checks mutation isolation. Rollback is `git revert 1974afa`.

## Not pursued

Each versioned request still visits all 100 candidate routes. The remaining
cost is spread across many small per-route checks, so going further needs an
index across routes that is invalidated by live configuration edits and keeps
both layers of tie-breaking. It scored 1.5.

`ExpressionMap` scans its keys on a case-insensitive miss. It is a `dict`
subclass that callers mutate through plain dict methods, so a lowered-name
index cannot be kept correct cheaply.

## Final verification

The optimization commits are `bbcce78`, `d10227b`, `9dd36d8`, `fcc8e58`,
`d0f2726` and `1974afa`, in order. `make local-ci` passed on `1974afa`: the
Python suite ran 2,130 tests with 1 skipped and 3 expected failures, with
Ruff, the type check, Markdown and shell lint, and both unchanged golden
checksums.

An actual uvicorn server on localhost passed GET, POST, HEAD, a streamed
request body, 404, 405, health, OpenAPI, docs, correlation echo and 50
concurrent requests.

`make verify` passed against the hello-subscription Docker stack built from
`2c907ce`, through the published gateway port: a 401 without a key, a 200
with the policy header applied, and the smoke script.
