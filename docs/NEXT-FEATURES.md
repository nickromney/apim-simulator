# Next Features

Apply the [agent operating model](AGENT-SYSTEM.md) to every roadmap item: identify its contract and owning abstraction, expose authored and effective state through shared management behaviour, make action effects inspectable, and attach focused outcome evidence. The completed [agent system plan](AGENT-SYSTEM-PLAN.md) establishes this operating foundation.

This file tracks open areas that would materially expand the simulator. It is not an acceptance log for work that has already shipped.

Feature status and evidence boundaries live in
[FIDELITY-CONTRACTS.md](FIDELITY-CONTRACTS.md) and the owner-test matrix in
[`contracts/contract_matrix.yml`](../contracts/contract_matrix.yml). A roadmap
item becomes supported only after its named subset, exclusions, Microsoft Learn
reference, and owner tests are explicit.

## Highest-Value Next Work

For improvements to existing gateway behaviour, start with the
[December 12 fidelity and performance review](performance/2026-12-12-gateway-review/README.md).
It includes measured costs, reproduction steps and acceptance criteria for each change.

### Broader Sample Compatibility Coverage

Keep growing the curated APIM sample fixture set under [`tests/fixtures/apim_samples/`](../tests/fixtures/apim_samples/).

Good additions are:

- widely used policy patterns
- behaviours that are easy to verify locally
- cases where the simulator needs to clearly label support as `supported`, `adapted`, or `unsupported`

### Better Import Fidelity

The bounded OpenAPI 2 JSON, 3.0.x and 3.1 importer projects operation IDs,
parameters, schemas, request/response representations, and examples. It follows
first-HTTPS server selection, required-query translation, body omission for
GET/HEAD/OPTIONS, and the reimport operation matching of a live service. See the
[implemented contract](FIDELITY-CONTRACTS.md#openapi-import--verified-subset).

Further work needs separate contracts for additional serialization, parameter
schema constraints, referenced components, `x-ms-paths`, and the OpenAPI 3.1 schema dialect.
External references and inferred security definitions remain excluded. Add
Azure comparison fixtures, as `tests/test_live_apim_import.py` does, before
extending fidelity claims.

### Broader Local Management Workflows

Expand low-risk local CRUD and operator-console workflows where they make the simulator easier to use:

- better editing flows for descriptive resources
- stronger persistence ergonomics for config-authored resources
- clearer management summaries for large imported configs
- conditional writes beyond [API-level policies](FIDELITY-CONTRACTS.md#api-policy-planning-and-conditional-apply)

### Runtime revision fidelity

Management-created revisions now support independent snapshots, `;rev=N`
routing, offline state, promotion and local release notes. Remaining work is
reconstructing complete snapshots from Terraform-imported revisions, arbitrary
source-API cloning, and broader live Azure differential fixtures. See the
[revision contract](FIDELITY-CONTRACTS.md#revisions-and-releases--local-snapshot-contract).

### More End-To-End Example Coverage

Prefer new examples that exercise shipped capabilities rather than speculative parity work:

- mixed auth flows
- richer mTLS examples
- policy-heavy examples that pair runtime behaviour with traces and OTEL

### AI Foundry Simulator Integration

The embeddings and moderation behind `llm-semantic-cache-*` and
`llm-content-safety` stay out of this repo (see
[ADR 0003](adr/0003-gap-closure-round.md)): both policies call other Azure services.
The AI Foundry simulator now exists as a sibling project,
[aifoundry-simulator](https://github.com/nickromney/aifoundry-simulator) —
sibling on GitHub, not necessarily adjacent on disk. The compose overlay
landed: `make up-ai-foundry` attaches the gateway to that simulator's
`aifoundry` Docker network with
[examples/ai-gateway/apim.foundry.json](../examples/ai-gateway/apim.foundry.json),
and `make smoke-ai-foundry` asserts the integration end to end (see
[AI-GATEWAY.md](AI-GATEWAY.md)). `llm-content-safety` is a thin adapted
client of that service's Content Safety API, and `llm-semantic-cache-*` is a
client of its embeddings deployment. The remaining work is Language PII
detection in the Foundry simulator for the `core-pii` fragment. Do not implement embeddings or
moderation logic here, and do not assume the two checkouts share a parent
directory.

### Workspaces

Workspaces are implemented: workspace-owned APIs, products, subscriptions,
named values, backends and policy fragments, a workspace policy scope,
host-based workspace gateways, and cross-workspace reference checks (see
[WORKSPACES.md](WORKSPACES.md)). Still not modelled: workspace-owned tags,
groups, schemas, version sets and notifications; ARM-shaped
`/workspaces/{id}/...` child routes; and workspace RBAC role names.

## Still Deferred

- External cache backends
- Full APIM expression-engine compatibility
- Full developer portal visual editing, custom widgets, and email delivery. Local branding, themes, pages, media, and draft/publish workflows are available at `/apim/portal`, and [notifications](EMAIL-NOTIFICATIONS.md) go to a local outbox.
- Full ARM or SDK wire compatibility

## Bar For New Work

1. The feature must be testable locally.
2. The feature must improve learning, debugging, or iteration speed.
3. The feature must document any adapted behaviour instead of implying Azure parity.
