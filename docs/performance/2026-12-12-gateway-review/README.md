# Gateway fidelity and performance handoff

Reviewed main at `22b992f371741a93e8f1b9e44008f6e679870cbd` on 12 December 2026.
All changes below are **open at the reviewed revision**. Check current code and
tests before starting. Keep these measurements as a dated baseline.

**First change** — repair the versioned benchmark and add a smoke test.
Then fix cancellation in `wait`. For performance work, start with policy
parsing if the workload uses dynamic named values. For memory work, start with
expired cache entries. Keep each change independently testable and reversible.

Read the [operating model](../../AGENT-SYSTEM.md) and
[optimization notes](../../GATEWAY-OPTIMIZATION-LEARNINGS.md). Report each
result with its revision, workload, regression tests and remaining uncertainty.

## How much fidelity to rely on

Use this simulator for local routing, policy development, authentication flows,
error handling and regression testing. The strongest evidence comes from
[replaying Azure recordings](../../../tests/fixtures/azure_capture/README.md),
including save refusals, backend requests and `context.LastError`. Expressions
cover a subset of C# and .NET. The management API, portal, identity model and AI
integrations have local adaptations. Validate distributed counters, multi-region
behaviour, protocol negotiation and deployment on the intended Azure tier.

The [contract matrix](../../../contracts/contract_matrix.yml) has 28 supported
subsets, 23 adapted contracts and one partial Terraform compatibility report.
The [catalogue](../../../app/policy_catalogue.py) has 56 primary entries
including structural elements, plus four aliases. These inventories measure
different things and cannot establish a percentage of Azure compatibility.

## First change — restore the benchmark

- [ ] Run the command below on the reviewed revision. The first warmup returns
  HTTP 401. Both generated APIs inherit `ApiConfig.subscription_required=True`
  even with gateway-wide anonymous access enabled.

  ```sh
  uv run --extra dev python scripts/benchmark_varying_gateway.py \
    --scenario versioned-routes --routes 100 --requests 2
  ```

- [ ] Set `subscription_required=False` on the two generated APIs in
  [the benchmark fixture](../../../scripts/benchmark_gateway.py#L58).
  Leave the gateway defaults intact. This is the only fixture adjustment
  used for the routing numbers below.
- [ ] Add a small deterministic smoke test for passthrough, expressions and
  versioned routing with changing IDs. Check the selected v2 operation and
  captured ID, the expression-generated upstream `X-Client-Label: DEMO` and
  response `X-Page: 2`, and the echoed bytes. Keep timing assertions out of
  unit tests. Confirm the varying wrapper actually substitutes IDs.

## Correctness and fidelity work

### 1. Cancel outstanding wait children

- [ ] In [Wait.apply_async](../../../app/policy_flow.py#L251), start two
  `send-request` children in a `wait for="any"` using an HTTPX mock transport.
  Block both on an event, cancel and await the parent, then release the event.
  The probe found two pending children and both response variables were
  written after cancellation. Ensure cleanup cancels and awaits outstanding
  tasks, propagates cancellation and prevents late writes. Cover `all` too.
- [ ] Separately, return 200 immediately from the first child and raise
  `httpx.ReadTimeout` immediately in the second. The first response variable
  was set but `any` raised `PolicyConnectionError`. Test each completion
  order and distinguish a clear winner from same-turn completions. Capture
  Azure's tie behaviour before promising a tie-break rule.

Keep [the recorded wait tests](../../../tests/test_live_apim_wait.py) green.
[Microsoft describes first completion](https://learn.microsoft.com/en-us/azure/api-management/wait-policy).
The [December 12 observations](../../WAIT-POLICY.md) differ from Learn on
save rules including required `for`. Forwarding inside a wait is still deferred.

### 2. Separate streaming from whole-body processing

- [ ] Use the [raw ASGI test pattern](../../../tests/test_client_disconnect.py)
  and an HTTPX asynchronous byte stream yielding three 8 KiB chunks with
  `Transfer-Encoding: chunked`. Record backend reads and nonempty ASGI body
  sends in order. Implicit forwarding, explicit `<forward-request />` and
  `buffer-response="true"` each emitted one 24 KiB body after the last read.
  With `false`, every read was followed immediately by a send.
- [ ] [Microsoft documents 8 KB buffering](https://learn.microsoft.com/en-us/azure/api-management/forward-request-policy).
  Test bounded coalescing in [the response path](../../../app/request_pipeline.py#L724).
  Assert delivery before EOF, final partial chunks, byte identity, SSE,
  disconnect cleanup and trace equivalence. Retain whole bodies when policies
  or caches need them. Measure first-byte latency and peak memory with slow
  simultaneous streams. This changes observable behaviour.
- [ ] Check [forward-request parsing](../../../app/policy_callouts.py#L382)
  against [the actual send](../../../app/request_pipeline.py#L1789).
  `http-version` is recorded but does not select the transport.
  `continue-timeout` is ignored. Document or flag unsupported settings and
  use a protocol-aware backend test before claiming support. Outbound HTTP/2
  availability depends on the gateway. The replay comparator strips the version.

### 3. Reclaim expired cache entries

- [ ] With a fake `PolicyRuntime.clock` at zero, store 10,000 unique one-second
  values, advance to ten seconds and look up one key. The
  [current lookup](../../../app/policy_cache.py#L116) left 9,999 expired
  entries resident. Check response-cache retention separately.
- [ ] Reclaim expired entries in bounded batches. Show that repeated churn
  reaches a stable retained size and that old expiry records cannot remove
  fresh replacements. Test TTL boundaries, reset counts and
  [same-request cache misses](../../../tests/test_live_apim_batch1.py).
  Preserve [recorded cache behaviour](../../../tests/test_live_apim_cache.py).
  Treat eviction of live entries as a separate capacity decision. Keep
  quota and rate counters independent.

### 4. Tighten the evidence behind fidelity claims

- [ ] Correct [the contract prose](../../FIDELITY-CONTRACTS.md#policy-expressions-and-policy-scopes--verified-subset)
  on workspace scope and AI policies. [Workspace policies](../../WORKSPACES.md)
  run between global and product as in [Microsoft's hierarchy](https://learn.microsoft.com/en-us/azure/api-management/workspaces-overview).
  [Semantic caching and content safety](../../AI-GATEWAY.md) are adapted
  clients of external embedding and moderation services. Check the matrix
  entries and their owner tests together.
- [ ] In [batch 2](../../../tests/test_live_apim_batch2.py#L315), constrain
  expected differences by field. Of 479 distinct calls, 24 forwarding cases
  have known differences. A new status mismatch on a case already differing
  by one header must fail. Investigate the dropped `Content-Type` on HEAD
  with 204 separately from capture and test-transport limitations.
- [ ] Record exclusions alongside each capture. The December 5
  [placement and error replay](../../../tests/test_live_apim_differences.py)
  checks 405 of 418 placement rows. Product and workspace placement lack
  recordings there. Of 160 included gateway calls, 61 check status alone.
  The [backend replay](../../../tests/test_live_apim_backends.py) has 15
  expected failures across six operations involving TLS and certificates.
  Preserve verification defaults while investigating these differences.

## Performance opportunities

Scores use impact × confidence ÷ effort, each rated 1–5. They prioritise
experiments. The profile percentages include callees and can overlap.

| Priority | Workload | Impact | Confidence | Effort | Score |
|---|---|---:|---:|---:|---:|
| 1 | Dynamic named values | 5 | 5 | 3 | 8.3 |
| 2 | Long-running gateways with alert rules | 3 | 5 | 2 | 7.5 |
| 3 | Expression-heavy policies | 4 | 5 | 3 | 6.7 |
| 4 | Large versioned catalogues | 5 | 5 | 4 | 6.3 |

For the isolated CPU probes use `time.thread_time_ns()`, three warmup batches
and ten measured batches. Report median time per call. Rerun the relevant
probe and profile on the current revision before choosing a change.

### 1. Avoid unrelated XML reparsing

- [ ] Count calls to `app.request_pipeline.parse_policies_xml` from
  [the policy stack](../../../app/request_pipeline.py#L1089). Use the
  expression fixture with its default global forward and a fresh cache per
  condition, reused for 13 batches of 50 calls. Add one unused static named
  value, then repeat with an environment override for that value. Parse
  counts including warmups rose from 2 to 1,300. Median stack CPU rose from
  4.3 to 401 µs. This probe made no vault calls.
- [ ] Cache documents independent of dynamic inputs first. Check direct and
  fragment references, display names, environment changes, secret rotation,
  validation failures and management reloads. Preserve per-request resolution
  and keep resolved secrets out of shared cache keys. Verify fewer parses
  with [named value tests](../../../tests/test_named_values_unit.py) and
  measure end-to-end impact separately.

### 2. Bound alert evaluation by the requested window

- [ ] Populate `MonitoringStore.request_buckets` and `bucket_seconds` with one
  request per second through the current second. Time 20 calls per batch
  to [evaluate](../../../app/local_monitoring.py#L71) with a single 60-second
  requests rule. At 60, 3,600 and 86,400 buckets the cost was 0.006, 0.076
  and 1.824 ms per evaluation. With no rules the scan disappears.
- [ ] Limit counting to relevant buckets or maintain rolling totals. Compare
  exact firing and resolution events with the old implementation for sparse
  histories, inclusive cutoffs, clock rollback, rule edits and multiple
  windows. Extend [monitoring tests](../../../tests/test_local_monitoring.py).

### 3. Build expression data on demand

- [ ] [Context construction](../../../app/apim_expr.py#L775) accounted for
  30.2% of the expression profile. Nine expressions built 72 maps and nine
  header views per request. Start by deferring header views until read.
- [ ] Verify header order, case, repeated values, intervening policy writes,
  body consumption, exception timing, scope validation, clocks and GUIDs.
  Keep evaluation state fresh. Run [expression unit tests](../../../tests/test_apim_expr_unit.py)
  and [Azure expression replays](../../../tests/test_live_apim_expressions.py).

### 4. Narrow versioned route selection

- [ ] [Route resolution](../../../app/proxy.py#L445) took 30.0% of the
  100-route profile. Each request visited 100 outer and 100 inner candidates
  and matched operation templates 51 times. Time 60 fresh IDs per batch
  targeting the last v2 operation, alternating catalogue sizes in ascending
  and descending order. Median resolution CPU at 10, 100 and 1,000 routes
  was 0.041, 0.193 and 1.996 ms.
- [ ] Try indexing the inner scan by version set, version and first literal
  operation segment. Retain wildcard and parameter candidates in declaration
  order. Test misses, ties, segment spelling, query precedence, forwarded-host
  fallback, protocols, workspaces, revisions, live edits and mutable route
  fields. Compare [selection counts](../../../tests/test_versioned_routing_performance.py)
  and outputs against a frozen baseline.

## Smaller and simpler

- [ ] Profile cold startup in fresh interpreters. One `python -X importtime`
  trace attributed 384 ms cumulatively to [telemetry](../../../app/telemetry.py)
  out of 1.83 s importing `app.main`. Try deferring OTLP exporters until enabled.
  Preserve logging, correlation and metrics in both modes.
- [ ] Measure Linux image layers before splitting dependencies. Tracked
  `app/` content totalled 3.85 MB including 1.25 MB of compressed Scalar and
  0.78 MB of compressed tokenizer data. Keep offline defaults and the shared
  Docker dependency layer. These file sizes do not predict image savings.
- [ ] Look for duplicate header, trace and completion logic in the 3,409-line
  request pipeline. Refactor separately from streaming changes and compare
  ASGI event order for buffered, streaming, cached and failed responses.

## Reproduce the gateway baseline

| Scenario | Requests/s | p50 ms | p95 ms | p99 ms | Peak RSS MiB |
|---|---:|---:|---:|---:|---:|
| Passthrough | 890 | 0.781 | 1.693 | 2.865 | 92.9 |
| Nine expressions | 425 | 2.091 | 4.314 | 5.601 | 94.4 |
| 100 versioned routes, varying IDs | 765 | 1.198 | 2.319 | 2.781 | 95.1 |

[Retained samples](samples.json) are from macOS arm64, CPython 3.13.18 and
Hyperfine 2.0.0. Each cell is the median of ten process results. Each process
sent 20 warmups and timed 400 sequential requests through ASGI with a mock
HTTPX backend and logging disabled. Peak RSS includes Python and the harness.
Throughput ranged from 681–976, 313–551 and 719–1,025 requests/s respectively.
These runs do not establish concurrent, Docker or Azure throughput.

From the repository root check Python 3.13, uv and Hyperfine first. For an
exact replay use the reviewed revision. The following creates the corrected
routing harness outside the checkout. After the fixture fix, use the committed
harness for both sides of an experiment instead.

```sh
uv run --extra dev python -V
hyperfine --version
export OUT="$(mktemp -d)"
git show 22b992f:scripts/benchmark_gateway.py |
  sed 's/version: ApiConfig(/version: ApiConfig(subscription_required=False,/' > "$OUT/routing.py"
uv run --extra dev python scripts/benchmark_varying_gateway.py \
  --harness "$OUT/routing.py" --scenario versioned-routes --routes 100 --requests 2
```

Expect two successful measured requests. Run on an idle machine with a fresh
output directory for each repeat. Hyperfine's three warmups append JSONL rows.
Discard those rows and require ten remaining results per scenario.

```sh
hyperfine --shell=default --warmup 3 --runs 10 \
  'uv run --extra dev --no-sync python scripts/benchmark_gateway.py --scenario passthrough --requests 400 --jsonl "$OUT/plain.jsonl"' \
  'uv run --extra dev --no-sync python scripts/benchmark_gateway.py --scenario expressions --requests 400 --jsonl "$OUT/expr.jsonl"'
hyperfine --shell=default --warmup 3 --runs 10 \
  'uv run --extra dev --no-sync python scripts/benchmark_varying_gateway.py --harness "$OUT/routing.py" --scenario versioned-routes --routes 100 --requests 400 --jsonl "$OUT/routes.jsonl"'
```

For profiling, run each inner command separately, replacing `--jsonl` and
its path with `--profile "$OUT/name.pstats"` using a unique name per run.
Compare application self time and cumulative time separately.

## Acceptance and verification

For each performance change, alternate frozen baseline and candidate in one
session using identical inputs and the same harness. Verify the imported app
path. Record the target function's profile, call counts, paired CPU and latency
distributions, throughput and memory. Re-profile after the change. Keep one
lever per commit so a regression can be reverted independently.

Document preserved ordering, tie-breaking, numeric and random behaviour where
applicable. Check bodies and traces with tracing on and off. Compare generated
goldens byte for byte before accepting a speedup. For intentional behaviour
changes, record the exact expected difference and its source in a separate
regression test.

```sh
uv run --extra dev pytest tests/test_gateway_performance_golden.py tests/test_versioned_routing_performance.py
uv run --extra dev pytest tests/test_live*.py tests/test_forwarding_fidelity.py tests/test_client_disconnect.py
uv run --extra dev pytest tests/test_workspaces.py tests/test_named_values*.py tests/test_routing_path_cache.py tests/test_routing_prefix_cache.py
uv run --extra dev pytest tests/test_policy_content_safety.py tests/test_policy_semantic_cache.py tests/test_apim_expr_unit.py
make compat
uv run --extra dev ruff check app
uv run --extra dev ty check app
```

At the reviewed revision these selections totalled 1,240 passes and 15 expected
failures. Both regenerated golden checksums matched. Five supported and three
adapted compatibility examples passed. The harness listed one unsupported
external cache example. Ruff and ty passed. The review used existing Azure
recordings and local probes. It did not run a live Azure comparison, Docker
smoke or the full local CI gate. Follow [repository guidance](../../../AGENTS.md)
for implementation, stack verification and pre-push checks.
