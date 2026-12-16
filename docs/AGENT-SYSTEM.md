# Agent operating model

This is the entrypoint for understanding, changing, and operating the simulator.
The system turns authored APIM-shaped intent into local request behaviour and
bounded evidence. The optimization target is a correct, reproducible outcome
per unit of observation, execution, and maintenance cost.

## Abstraction tower and authority

| Layer | Question answered | Authority and implementation |
| --- | --- | --- |
| Intent and fidelity | What result may we promise? | [Scope](SCOPE.md), [fidelity contracts](FIDELITY-CONTRACTS.md), [contract owners](../contracts/contract_matrix.yml) |
| Authored state | What has the operator specified? | `app/config.py`, configuration files, `app/management_service.py`; [lifecycle](LOCAL-LIFECYCLE.md) explains persistence |
| Effective state | What will execute in this request context? | `app/resource_projection.py`, `app/proxy.py`, `app/effective_policy.py`, `app/policy_inspection.py` |
| Execution | How does intent become a result? | `app/main.py` composes; `app/request_pipeline.py` orchestrates; `app/policy_parser.py` parses policies and `app/policy.py` runs them, with each element in its own `app/policy_*.py`; security, backend, and HTTP helpers own their semantics |
| Observation | Why did this request produce this result? | Replay and traces in `app/management_api.py`, `app/telemetry.py`, local monitoring; [console](OPERATOR-CONSOLE.md) |
| Evidence and learning | Which claims survive another run? | Owner tests, focused regressions, dated reports, ADRs, concise [agent guidance](../AGENTS.md) |

Each layer exposes a smaller vocabulary than its internals. Interfaces adapt
into shared application behaviour: CLI, console, portal, import, and direct HTTP
must not acquire competing policy, authorization, or persistence engines.
A change is complete when authored state, effective state, observed behaviour,
and its stated fidelity boundary agree.

Distinguish seeded configuration, current in-memory state, persisted state,
and time-dependent runtime state (caches, counters, breakers, traces). Reading
a seed file does not establish what a running gateway currently does. A trace
is evidence for one request and context; a report is evidence for its recorded
revision and environment. Capability inventory is navigation, contracts bound
claims, and local tests do not establish live Azure parity.

## Operate with a tight feedback loop

1. State the desired observable result and select its contract. Record unknowns
   explicitly. Find the owner test before reading large implementation files.
2. Identify the target: base URL, stack/project/slot, API and operation IDs,
   credentials required, persistence mode, and external dependencies. Read
   [local addresses](LOCAL-ADDRESSES.md) and lifecycle only when operating stacks.
3. Observe narrowly: `apimsim status`, then `api ID` and `operations ID` for the
   relevant resource. Use `summary` only when cross-resource relationships are
   needed; it can include sensitive subscription data and require broader access.
   For initial cross-resource orientation, `inspect` collects five metadata GETs
   in one report. Check `complete` and each observation before drawing conclusions;
   `atomic: false` means the reads can see different instants or workers.
4. Inspect effective policy for the relevant scope and product. For an API-level
   policy, use `plan-policy` to validate the proposed XML and review the live diff.
   Use `extract-api`, `plan-api`, and `apply-api` to promote the OpenAPI
   definition and authored policies together. [Practice APIOps locally](APIOPS.md)
   Capture the authored resource before replacement for other scopes.
5. Apply one bounded change. Read back the changed resource. Verify a positive
   case and the relevant negative or boundary case; inspect the returned trace
   when causality is uncertain. Replay can invoke backend side effects and
   modify counters/caches even when its HTTP method is GET.
6. Retain the smallest durable result: regression for behaviour, contract update
   for a promise, ADR for a design tradeoff, or an agent rule for a recurring
   repository trap. Record commands, revision, environment, observed result,
   and remaining uncertainty in reports. Keep credentials and sensitive bodies
   in local temporary artifacts rather than committed evidence.

Completion requires the expected result, applicable focused checks, a reviewed
diff, and an explicit statement of skipped verification. The CLI's offline
`--dry-run` checks request construction. For API-level policies, pass the ETag
from `plan-policy` to `apply-policy` to guard the write on one gateway process.
Replan and review after HTTP 412. [Review and apply an API policy](MANAGEMENT-API.md#review-and-apply-an-api-policy)

## Machine interface

Run from the repository with `uv run apimsim`. Global flags precede the verb.
Set `APIM_BASE_URL` to the gateway address. Use `APIM_CLIENT_ID` and
`APIM_CLIENT_SECRET` for a local client (the CLI requests a token for you) or
`APIM_BEARER_TOKEN` for a token you already hold.
[Give an agent access to selected APIs](MANAGEMENT-API.md#give-an-agent-access-to-selected-apis)

```bash
uv run apimsim commands
uv run apimsim status
uv run apimsim inspect
uv run apimsim apis
uv run apimsim api weather
uv run apimsim policy --effective --product-id starter api weather
uv run apimsim plan-policy weather --file policy.xml
uv run apimsim apply-policy weather --file policy.xml --if-match "$POLICY_ETAG"
```

`commands` is offline, versioned JSON describing implemented CLI verbs, HTTP
paths, effects (`read`, `write`, `execute`), and deletion confirmation. It is
CLI discovery, not a runtime capability or permission claim. `--dry-run` is
offline JSON built by the execution planner, without sending HTTP or emitting
the selected credential or credentials embedded in the displayed base URL.
The preview identifies the base URL separately from the relative request path.
It includes the supplied body verbatim, which may be
sensitive. Deletion previews work without `--yes`; execution still requires it.
`inspect` returns a versioned report of health, status, service, APIs, and products,
with each path, HTTP status and body, or a bounded transport-error label.
It continues after failed observations and exits 1 if any observation failed.
It excludes subscription collections, policy content, and traces; returned
metadata can still be sensitive. It is not a configuration export, permission
inventory, inference readiness test, or transactional snapshot.
For an API-scoped identity, use `apis` to list the permitted APIs. The broader
`inspect` report can contain HTTP 403 results for service-wide observations.
Server responses for individual commands retain their existing JSON shapes. Success exits 0, command
or HTTP failure exits 1, and transport failure exits 2; argparse usage errors
also exit 2. A successful replay command means the replay endpoint succeeded;
check `response.status_code` to determine the gateway request outcome.

## Find context by task

| Task | Read next | Cheapest useful verification |
| --- | --- | --- |
| Policy/auth behaviour | Relevant fidelity contract, owner tests, containing policy helper | Focused owner/regression tests; effective policy plus positive/negative request |
| Routing, expression cache, benchmark | [Optimization notes](GATEWAY-OPTIMIZATION-LEARNINGS.md) | Focused equivalence tests; benchmark only for a performance claim |
| Gateway fidelity and performance backlog | [December 12 review and handoff](performance/2026-12-12-gateway-review/README.md) | Reproduce the selected finding and run its owner tests |
| Management/import | `management_service.py`, corresponding projection/import module | Round-trip and failure-preservation tests |
| Console/portal | [Console](OPERATOR-CONSOLE.md), [portal adoption](PORTAL-ADOPTION.md), nearest package manifest | Package check and relevant interaction test |
| Stack/lifecycle | Example README/Makefile, [lifecycle](LOCAL-LIFECYCLE.md) | Compose config; smoke through published host ports |
| New compatibility claim | [Contract matrix](../contracts/contract_matrix.yml), [next features](NEXT-FEATURES.md) | Named subset and exclusions, owner regression, separate Azure evidence if obtained |

Start with focused Python checks using `uv run --extra dev pytest PATH` and
`uv run --extra dev ruff check CHANGED_FILES`; broaden according to dependencies
and repository gates. Reuse a running minimal stack when its identity and state
are known. Add OIDC, TLS, OTEL, LocalStack, or cloud validation only when the
claim requires it. Bound retries; after unchanged failures, revise the causal
hypothesis rather than repeating expensive runs.

## Design constraints for subsequent work

Preserve stable resource IDs across authored, projected, executed, and observed
views. New control surfaces should expose target, effect, inputs, failure, and
verification without requiring browser reconstruction. Observations should
preserve causality and request bodies without changing execution semantics.
Configuration persistence failures must preserve the last valid state.
Keep new cross-cutting semantics in their owning module and adapt every client
to it. Accretive improvement means adding verified knowledge while retiring
superseded guidance; dated historical evidence stays dated.

## Foundry composition and sibling comparison — 2026-10-06

Reviewed AI Foundry simulator GitHub HEAD `e7be021b34` and its agent-model
change `387fd1dbf0`, matching the local checkout. Adopted its bounded inspection
report pattern: explicit non-atomicity, per-observation failure preservation,
and versioned JSON. APIM inspection stays on APIM metadata rather than copying
Foundry deployment/cache/safety semantics. Existing narrow reads remain the
cheapest choice when the target is already known.

APIM owns routing, gateway authentication, policy evaluation, and gateway token
budgets; Foundry owns deployments, model outputs/usage, service-side semantic
cache, and content filtering. For a discrepancy, compare the same payload
and deployment directly and through APIM, checking status, headers, usage,
error body, and SSE terminal markers. Gateway subscription credentials and
Foundry inference/admin credentials have separate authority. A successful
health observation establishes neither management authorization nor model
readiness. Process-local state is independent across services and workers.

Start Foundry before attaching APIM to its `aifoundry` network; stop APIM before
Foundry. The [Foundry-owned pairing lab](https://github.com/nickromney/aifoundry-simulator/blob/e7be021b34/examples/apim-integration/README.md)
uses host port 8030 and tests broader forwarding, including Responses; its smoke
flushes Foundry's semantic cache. APIM's `make smoke-ai-foundry` exercises its
own token-budget fixture. Pick the lab matching the claim and account for smoke
side effects. Service-side semantic caching/content filtering do not implement
the deferred APIM policy elements. This comparison inspected source and remote
history; it did not rerun sibling tests or container pairing smoke.
