# Gateway optimization learnings for agents

Use these notes when changing expression compilation, route matching, or their
benchmarks. They capture semantic dependencies and verification traps found in
the October 2026 optimization work. Use your existing optimization skill for
the general workflow. Measurements and historical proofs live in
[the initial report](GATEWAY-PERFORMANCE.md),
[the follow-up report](GATEWAY-PERFORMANCE-FOLLOWUP.md) and
[the request-overhead report](GATEWAY-PERFORMANCE-MIDDLEWARE.md).

## Expression validation is part of the cache key

Identical expression text can be valid inside a multi-statement scope and
invalid outside it. `_validate_ast` depends on the available local **names**,
so `compile_expression` in `app/apim_expr_translate.py` keys compilation by
`(stripped_expression, frozenset(local_names))`. A text-only key can reuse code
that should have failed unknown-name validation.

`translate` in the same module has a second cache, keyed by the text alone.
That is safe only because a `Program` holds statement structure and expression
text and nothing in it has been checked against local names: every expression
inside it still goes through `compile_expression` when it runs, with the names
in scope at that moment. Do not move name validation, or anything else that
depends on scope, into `translate` without extending its key.

Cache the compiled code, then construct the evaluation environment and
`TryGetValue` closure for every evaluation (`build_environment` in
`app/apim_expr_runtime.py`). Those closures reference the current local
dictionary; GUIDs, clock reads, and consuming body reads remain runtime
effects. Namespace objects such as `DateTime` are shared across evaluations, so
they must stay stateless. Interpolation is split lazily and evaluated hole by
hole, so earlier holes run before a later one fails.

Transfer check: execute the same text with different local-name sets, then with
the same names and different values. Verify both rejection behaviour and fresh
results. See `tests/test_apim_expr_unit.py` for scope, GUID, body, and eviction
cases. If validation acquires another dependency, extend the key before reusing
compilation across that dependency.

## Message views build their parts on first read

`build_expression_context` runs for every evaluation. `context.Request` and
`context.Response` (`_ExpressionRequest`, `_ExpressionResponse` in
`app/apim_expr.py`) now hold the cheap scalars and build headers, query,
matched parameters, body and both URLs on first read, once per view. Keep
these boundaries:

- A view still belongs to one evaluation. Do not share views or parts between
  evaluations or requests: the body's consume callback and the policy-modified
  headers and query are per-evaluation state. Laziness is safe only because
  every caller builds the context and evaluates at once, and the only request
  mutation during an evaluation is a body read, which goes through the view's
  one `CalloutBody`.
- What can fail is checked in the constructor, in the old order, so a failure
  still comes from `build_expression_context`, before evaluation: `urlsplit`
  on the original and backend URLs (cached, so this costs nothing later), and
  a header or query view whose source is not certain to build
  (`_views_cannot_fail`; a policy can set `_request_headers` to a JObject).
- The `PolicyRequest` is reached only through `_source`, a function in a slot.
  The expression validator refuses `_` members; the liquid renderer walks them
  but stops at callables, and `__slots__` leaves no `__dict__` to walk.

Transfer check: compare every part against a frozen copy of the old eager
construction, count `_header_view` and `_query_view` calls for an expression
that reads neither and for one that reads headers twice, and assert the
failure cases still raise from the build. See
`tests/test_apim_expr_lazy_context.py`.

## Routing reuse belongs inside the eligibility boundary

The outer route loop formerly repeated full version-selection scans. Within
one synchronous request and host-candidate group, `_resolve_versioned_route`
depends on the source route's version-set ID and effective API prefix. The
method, incoming path, query, scheme, configuration, and candidate hosts are
fixed for that scope. Its key is therefore
`(route.api_version_set, route.api_path_prefix or route.path_prefix)`.

Keep these less-obvious boundaries when reusing a winner:

- Check each outer route's host, protocol, online status, and API prefix before
  consulting the cache. A cached winner does not make another source route
  eligible.
- Allocate the cache inside each host-group loop. A forwarded-host miss must
  allow a fresh selection for the direct host.
- Use membership checks to distinguish an absent entry from a cached `None`.
  Unknown or missing versions otherwise keep triggering full scans.
- Retain exact prefix spelling. Segment versioning reconstructs the upstream
  path with that spelling; case-folded matching does not imply interchangeable
  output paths.
- Keep outer declaration indexes and inner strict-greater precedence checks.
  Reusing a winner must preserve both layers of tie-breaking.

Retain the selected operation's final `RouteMatch` with its `ResolvedRoute`.
Caching only the selected route left a winner rematch for every outer route.
These objects contain mutable configuration and parameter dictionaries, so
their reuse stays inside the request/host group. The request pipeline copies
matched parameters before policy execution; preserve that ownership boundary.

Transfer check: cover header/query/segment versions, misses, host fallback,
prefix casing, exact ties, and a changed config on the next request. Count both
selection scans and final operation matches. A reduced scan count alone missed
the second source of repeated work. See
`tests/test_versioned_routing_performance.py`.

## Immutable values let live configuration stay live

`RouteConfig` fields can change between calls. Cache pure helpers using their
current string inputs, leaving effective-prefix selection outside the cache:

- `_path_segments(path)` retains tuples of strings. All callers were audited
  for read-only operations before changing its private return type. A cached
  list would let one caller modify later matches.
- `_matches_api_path(prefix, path)` retains a boolean. Its caller only needs
  eligibility, so caching a whole `RouteMatch` would unnecessarily share a
  mutable parameters dictionary.

Preserve the supplied strings and existing normalization: interior empty
segments, percent escapes, dot segments, backslashes, and captured parameter
casing still matter. Literal case folding remains in the matching helpers.
Each match continues to allocate fresh parameter dictionaries.

The process-wide caches each cap entries at 1,024; that caps entry count, not
bytes. Transfer checks must exceed capacity, revisit evicted inputs, mutate
route fields, and mutate one returned match's parameters before matching again.
See `tests/test_routing_path_cache.py` and
`tests/test_routing_prefix_cache.py`.

## A route index may only narrow, never decide

`_RouteIndex` in `app/proxy.py` removes the two O(routes) scans per versioned
request. It is derived only from the identity and order of `config.routes` and
five fields per route: `api_version_set`, `api_version`, `api_path_prefix`,
`path_prefix` and `url_template`. Hosts, protocols, methods, gateways, online
state and version-set schemes stay live; adding any of them to the index would
need its own invalidation.

Staleness has two detectors. `RouteConfig.__setattr__` bumps a generation
counter when one of the five fields is assigned, and the index keeps a tuple
snapshot of the route objects, compared by identity, so reordering, appending,
removing or swapping in equal copies all rebuild it. Writes to other fields do
not rebuild. A `;rev=` request has a per-request config and takes the linear
scan.

The index is a superset pre-filter kept in declaration order. Version groups
in the outer loop pick their lowest eligible member, which is the only one the
linear `(precedence, -index)` comparison could choose. The inner scan offers a
version bucket's routes whose first literal operation segment matches the
request, plus every route without one. Merge sub-lists by declaration index:
an exact tie can span a literal at one depth and a route from another prefix.

Transfer check: compare `resolve_route(..., use_index=False)` with the index
path on randomised configs, mutate each indexed field and the list between
requests, and include nested prefixes that tie across sub-lists. See
`tests/test_routing_index.py`.

## Configuration size has its own costs

`scripts/benchmark_scale.py` measures load, `create_app`, per-request routing and
the management API at 10, 100 and 1,000 APIs of ten operations each. Run it
against a frozen copy with `--app-root`, and read CPU time (the default) rather
than wall time. A configuration of n operations holds n materialised routes, so
10,000 routes is the realistic upper size.

- A write through `app/management_api.py` used to deep-copy the whole
  configuration twice (the handler's copy, then the service's staging copy);
  the next section covers the second. Routers that make their own
  `model_copy(deep=True)` still copy twice. The copy,
  not validation, was most of a write. The configuration models inherit from
  `_FastDeepCopyModel`; a new model in `app/config.py` must too
  (`tests/test_config_scale.py` fails otherwise). It treats only exact `str`,
  `int`, `float`, `bool`, `None` and `bytes` as atomic, and keeps the memo that
  makes a list held by a route and its API one list in the copy.
- `persist_or_apply_config` copies without the routes `_prepare_config` will
  rebuild (`copy_for_staging`). It keeps routes whose API is not in `apis`,
  because `_validate_open_product_associations` reads them before the rebuild.
- Policy syntax and policy references are functions of the text. A management
  write validates every text again, and a materialised route repeats its API's
  text. Both are kept per text (`_SYNTAX_VALID`, `_ELEMENT_REFERENCES`). This
  helps the second and later validations, not the first one at start-up. After
  a configuration passes, both are cut back to its texts, so they are bounded
  by the configuration and not by how many edits the process has seen. Only
  passes are kept for syntax. References keep raw attribute values: turning one into an ID
  reads named values, which are live configuration, so that stays per call.
- Unversioned routes are filed in a trie by their literal leading segments
  (`_literal_leading_segments` in `app/proxy.py`), the same superset pre-filter
  rule as the version buckets. A template that cannot be split is left
  unconstrained so it still raises from `match()`. What remains per request is
  the identity check in `_RouteIndex.is_current`, linear in routes (about 7 ns
  each).
- Materialising a route through pydantic's validator is faster than a Python
  check of each value followed by filling the instance in directly (about 36 ms
  for the validator against 44 ms hand-built, for 10,000 routes, measured in
  separate processes). Do not replace
  `RouteConfig(...)` in `_operation_route` with a hand-built instance.
- `_routing_references` yields its references from one loop. It made four
  generators per API and per operation, 44,000 for 1,000 APIs.
- `import yaml` waits for a YAML import document. The next section covers the
  rest of start-up.

Transfer check: compare each lever with the code it replaced on randomised
configurations that include edits between calls, and count calls
(`tests/test_flat_routing_index.py` counts `RouteConfig.match` calls).

## A handler's private copy is staged without a second copy

`_config_for_management_write` in `app/management_api.py` copies the live
configuration for one handler, and `persist_or_apply_config` then copied it
again so a rejected write could not touch what the handler held. The copy made
by `private_copy_for_write` is registered by identity (weakly, so the registry
cannot outgrow the copies in flight), and the write takes that object over once
(`ManagementService._stage`), keeping only the routes `copy_for_staging` keeps.
Anything not made by `private_copy_for_write`, the live configuration included,
is still copied.

Keep these properties when adding a write path:

- The handler must not read or edit its copy after handing it to the write. The
  write rebuilds routes and revisions on it, and on a rejected write it is half
  built. Every `persist_or_apply_config` caller built on `_config_for_management_write`
  was checked for a use of the name after the call (an AST walk of `app/`, no
  hits); a new one needs the same check. Reading the result, `updated`, is what
  handlers do.
- Do not put an object from the live configuration, or one kept by a cache,
  into the private copy without copying it. The staging copy used to cut that
  link; now the published configuration is the handler's object.
  `tests/test_private_write_copy.py` checks that no mutable object is shared
  between the configuration a write replaced and the one it published, and
  running the whole suite with that check wrapped around every write (1,486
  writes, 1,257 through this path) found none.

Transfer check: replay randomised write sequences, rejected ones and in-place
edits between writes included, in separate processes against a frozen tree and
compare the digest of every model field after each step. A copy that is
shallow, or a write that takes over the live object, fails it at once.

## Start-up work waits for its first use

Importing `app.main` and building an application were most of a short test
and a visible part of a container start. `tests/test_lazy_imports.py` runs a
fresh interpreter and fails if one of these is loaded early again.

- The OpenTelemetry SDK and exporters load in `app/telemetry.py` when
  telemetry is configured, and `graphql` loads in `app/graphql_resolvers.py`
  when a resolver or a schema is first used. An import at module level in
  either file undoes this.
- `app.main:app` is built by the module's `__getattr__` on first read, which
  is what uvicorn does. An `AttributeError` raised while building it is
  re-raised as a `RuntimeError`; left alone, Python reports it as "module has
  no attribute app" and the cause is lost.
- The management router is built once per process. Its handlers reach the
  application they are serving through a `ContextVar` set per request, so a
  second application in the same process cannot see the first one's
  configuration. A handler that closes over an application object breaks that;
  `tests/test_shared_management_router.py` interleaves two applications.
- The OpenAPI and OpenTofu importers (`app/openapi_import.py`,
  `app/terraform_import.py`) load when an import request first needs one.
  `tests/test_lazy_import_modules.py` fails if `app/management_service.py`
  imports them at module level again.
- Validation parses each policy text once and hands the tree to the syntax,
  reference and effective-policy checks. A check that needs the text again
  should take the tree.
- `GatewayConfig.__deepcopy__` pauses the cyclic collector for the copy. The
  copy allocates enough containers to trigger several full collections that
  can free nothing.

## Secret masking walks one frame per level

`mask_secret_data` in `app/named_values.py` copies a JSON-like value with the
named-value secrets redacted. It runs on trace output, so its depth limit is
the depth of body a traced request can carry. Keep one Python frame per
nesting level: the dispatch function `_masker` returns the copier and the
caller calls it, so dispatch adds no depth. Two frames per level halved the
depth and turned a traced 200 into a 500 for a deeply nested body.
`tests/test_secret_masking_walk.py` holds the depth to the walk it replaced.

Use `mask_each` for a list of records; it reads the secrets once for the list.

Dict keys are not masked by default: a projection's keys are model field names, a PUT writes the answer
back, and a field called `api_version_set` with a secret `api` would be renamed (a console PUT then got 422).
Ask for keys with `keys=True` (`_keyed_copy`, the same walk with its own dict and list copiers, still one
frame per level) only where keys are data and the answer is not written back: the API export, the
monitoring GETs and the security posture. Two keys equal once masked become one entry: it keeps the place of
the first and the value of the last. A key costs a memo lookup (`_key_memo`, rebuilt for each walk), and an
exact `dict` over `_SCAN_KEYS_FROM` keys is scanned once as a whole (a subclass may iterate something other
than its keys, so it takes the per-key path). Against the default walk, which is the code it was before,
keyed masking costs about 27% (100 listed operations), 13% (2,000-key dict), 39% (500-path map) and 38% (a
300-deep nest) more CPU; the default and a traced request are within noise of it.

The policies GET is not masked, plain or `effective`: it is authored text that the console reads and PUTs
back, so a mask in it would be stored, and `{{name}}` references are not resolved in it. The repo's handling
of a literal secret in an export is to refuse it, not to mask the read.

A new management or monitoring answer must go through `mask_secret_data`, with the configuration in force
when it is read: `tests/test_management_secret_sweep.py` calls every GET route of every router with each
role and fails if a secret named value is in a body or header.

A secret is masked in any letter case, because a value can be recorded in
another case than it was stored in (a host name is lower-cased). `_redact` is
the walk's deepest frame, so the case-blind check is written out in it and the
patterns are compiled at the walk's entry: a helper call from `_redact`, or a
compile there, takes levels off the nesting a traced body can have. A text
shorter than every secret is skipped, and an ASCII text is lower-cased and
searched with `in`; only other texts reach the case-blind regular expression.

## Per-request scans over configuration need a bound

Three request-path costs grew with configuration size and none showed in the
three original benchmarks, which use a handful of subscriptions and named
values. `scripts/golden_pipeline_extended.py` holds their outputs.

- `authenticate_request` looked the subscription key up once per scope it
  tried. The search result is kept in a `ContextVar` for the length of one
  call, never across requests, because subscriptions are live configuration.
- Whether named values are dynamic depends on each value's override variable
  name. The names are a function of the identifiers and are kept for the last
  16 sets of identifiers. The entries and the environment are still read on
  every request, so an edit or a newly set variable counts on the next one.
- `MonitoringStore` keeps running totals and finds a window's start with
  `bisect`. An alert rule over a day of records was a scan of the day on every
  request.

## A shortcut over live configuration must never cost more than its scan

`scripts/benchmark_scale.py --scenario request-scale` sends whole keyed requests
against 1,000 APIs, 5,000 subscriptions, 1,000 named values and 500 products.

- An index for `SubscriptionConfig.lookup_subscription_by_key` and
  `find_by_id` was built, reviewed as correct and not kept. Staying right
  against in-place edits took an assignment hook on two models, an identity
  snapshot of the table, a position hint so that a key near the top was not
  slower than its scan, and weak references so a dropped configuration was
  released: about 230 lines for 40% of a request at 5,000 subscriptions and
  nothing below a few hundred. Both lookups are still scans.
- `secret_named_value_map` runs for every error row and traced request. A value
  that is neither secret nor Key Vault-backed can never be in it, so from 32
  values up it is not resolved; inside a request a `_DeferredResolution` keeps
  the fields and one copy of the environment, so a later read in the same
  request still sees the value as it was when the map ran. A later call in the
  same request skips a value it finds deferred; resolving it again made five
  calls in one request slower than the eager code.
- `_RouteIndex.is_current` still walks every route. No cheaper check found was
  as strong: comparing the list with `==` and counting `RouteConfig.__eq__`
  calls would be 16 times cheaper, but a monkeypatched `__eq__` or a subclass
  overriding it could hide a replaced route.

Transfer check: compare with the eager code while editing entries and the
environment between the map and later reads
(`tests/test_secret_map_deferral.py`), and time an answer at the top of a
table as well as one at the bottom.

## A profile overstates functions made of many small calls

cProfile charges a fixed cost per call, so a function that makes thirty tiny
calls looks several times more expensive than it is. Two levers chosen from
the profile alone, a precompiled plan for literal policy attributes and a
cache of element names, measured about 1% of CPU in separate processes and
were not applied. Confirm a profile's ranking with CPU time against a frozen
copy before writing the lever, and prefer call counts to cumulative time when
comparing two versions.

## A shortcut that skips work also skips what that work could raise

A "certainly valid" check for `validate-content` was written to answer before
`jsonschema` ran, with its compiled form cached per schema text. It measured
about 790 µs down to 500 µs a validated request and was withdrawn after three
reviews. Each review found a different way for it to accept a request the old
path fails:

- a nested `$schema`, a percent-encoded `$ref`, an `id` on a pointer path and
  joined `patternProperties` expressions, where `jsonschema` and the check
  read the schema differently;
- a cache that kept about 18 bytes per byte of schema text, and a miss that
  cost more than the code it replaced;
- a cache hit that skipped normalising the schema, and with it the
  `RecursionError` the old path raises for a deeply nested schema. Limiting
  depth on the normalised schema was not enough, because normalisation
  discards parts it has already walked.

The old path's exceptions are behaviour: a policy that raises gives the caller
a 500. A shortcut has to prove that everything it skips would have returned,
at the stack depth of every call site that shares the cache entry. If that
proof needs its own machinery, the shortcut costs more than it saves.

## A differential oracle can share the bug under test

Loading an old `proxy.py` beside the current `RouteConfig` can make both routers
call the same changed matching helpers. Agreement then establishes selection
equivalence while missing a helper regression.

Freeze the baseline's configuration helpers too, or run baseline and candidate
apps in separate processes. Compare operation matches, prefix matches, path
segment contents, and the current `matches_api_path` wrapper against the old
prefix helper independently. Compare selected route, rewritten path, matched
parameters, query names, and exception type/message, including misses.

For expression and policy oracles, freeze nondeterministic clock/GUID outputs
while recording body state after evaluation and repeated consuming reads.
Returned values alone cannot detect a changed body-consumption side effect.
The committed golden generators and fixtures provide reusable cases; the
large randomized differential probe reported in the follow-up was a temporary
validation artifact, not a checked-in test command.

## Archived Python code needs explicit import selection

In this editable installation, setting `PYTHONPATH` alone did not reliably
select the archived app when executing the current benchmark script. Insert
the archived root at `sys.path[0]` before importing `app`, and verify the loaded
`app.__file__` belongs to that root. Otherwise a baseline run can silently
measure the candidate twice.

`scripts/benchmark_varying_gateway.py --app-root <archived-root>` implements
the early path insertion and runs the same current harness for both sources.
Keep the harness and backend behaviour identical; change only the selected app
source. The follow-up report has archive and invocation commands.

## Benchmark output has two distinct warmup layers

The core harness excludes 20 internal gateway warmups from request samples.
Hyperfine's three process warmups still execute the command and append JSONL
rows. Use a fresh JSONL file per condition, discard its first three rows, and
assert ten measured rows remain. Reusing an append file can silently mix runs.

Hyperfine wall time includes imports, startup, and gateway warmups. The JSON
request metrics isolate the measured gateway loop. These two timers support
different claims, especially after routing gets fast enough that startup is a
large fraction of process time.

The varying-path wrapper changes IDs during warmups and measurement, reducing
cross-request reuse while retaining within-request repetition. It also asserts
that the intended URL substitution actually ran. A repeated URL can otherwise
hide the cost of new keys and cache churn.

Compare workload variants separately. Multiplying the original fixed-URL
speedup by the varying-ID follow-up gain mixes experiments. The approximately
27-fold combined routing figure is a historical fixed-URL comparison across
different days and request batch sizes; expression throughput is a separate
workload. Keep those qualifications when summarizing the reports.

## Function middleware costs more than the work inside it

Starlette wraps each `@app.middleware("http")` function so that the rest of
the application runs in a second task behind a memory stream. That cost is
paid on every request and does not show up under the function's own name in
a profile; it appears as anyio and task-group frames. Two such functions cost
more than routing and policy together in the passthrough benchmark.

Write request-path middleware as a plain ASGI class registered with
`app.add_middleware`, and add it only when its feature is configured. See
`_SelfHostedReadOnlyMiddleware` and `_ObservabilityMiddleware` in
`app/main.py`. Keep these properties when changing them:

- Observe on the first `http.response.start`, before forwarding it. Metrics,
  the access log and the monitoring record are taken at response start, and
  response headers can only be added to that message.
- If the application raises before a response starts, or returns without one,
  record a 500 and re-raise. After a response has started, keep its status.
- Reset the correlation ID in `finally`.
- Keep the stack position. `add_middleware` wraps outermost-last, so moving a
  registration changes which layer sees an error first.

Transfer check: run a request corpus through the old and new application in
separate processes and compare responses, log records and monitoring records.
Fix `PYTHONHASHSEED` and mask the random activity ID first; the catch-all's
OpenAPI `operationId` and the `Allow` header order depend on set ordering and
differ between processes without any code change. See
`tests/test_observability_middleware.py`.

## The route guard reads first segments once

`_skip_routers_that_cannot_match` in `app/main.py` replaces `matches` on each
top-level included router whose routes all start with a literal first
segment. The segment set is read when the application is built. Register a
new router before that call, or its paths are skipped. A router with a
parameter in first position is left unguarded, which is what keeps the
catch-all proxy reachable. `tests/test_app_composition.py` compares guarded
and unguarded answers for every registered path.

## Compare against a frozen copy in the same invocation

Throughput for unchanged code differed by 10% or more between sessions on the
same machine, which made a 10% lever look like 20% to 55% against an earlier
baseline. Freeze the preceding source with `git archive`, then alternate it
with the candidate in one Hyperfine invocation. `--app-root` on the varying
wrapper only supports versioned-routes, because it asserts that ID
substitution ran; for passthrough and expressions use a small launcher that
inserts the frozen root at `sys.path[0]` and checks `app.__file__`.

## Forwarded-protocol smoke tests need the intended trust settings

`network_security.allow_simulated_forwarded_headers` defaults to false.
A localhost client sending `X-Forwarded-Proto: https` does not by itself enable
simulated forwarding. The initial real-HTTP fixture omitted that setting and
correctly got a 404 for an HTTPS-only API.

Set the explicit local-simulation option when that is the scenario under test,
or configure the intended trusted proxy. Keep default rejection as a separate
case. Changing protocol checks to satisfy an incorrectly configured fixture
would weaken the gateway's trust boundary. See the protocol test in
`tests/test_routing.py` and forwarding logic in `app/network_security.py`.
