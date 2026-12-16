# Scope

The [agent operating model](AGENT-SYSTEM.md) maps this scope to code ownership and the local control/verification loop.

This is an unofficial, independent personal project. It is not affiliated with,
endorsed by, or supported by Microsoft. The default local examples need no Azure
account or cloud resources. Azure comparison runs are separately opt-in.

This repository is not trying to clone all of Azure API Management. It is a local learning and iteration tool with a deliberate bias toward gateway behaviour, policy experimentation, auth flows, networking scenarios, and management-surface workflows that are useful in development.

The project promises fidelity only for a named feature subset. Read
[FIDELITY-CONTRACTS.md](FIDELITY-CONTRACTS.md) with the contract matrix before
relying on a behaviour. Contracts use `supported` for a documentation-backed
subset, `adapted` when local behaviour intentionally differs from APIM, and
`unsupported` for features outside the project.

## Supported Now

- Config-driven gateway routing and upstream proxying
- Service metadata, APIs, operations, products, subscriptions, version sets, backends, named values, policy fragments, tags, users, groups, loggers, and diagnostics in local config
- Product publish state and approval-required flows, with APIM subscription lifecycle states; publication controls consumer-portal discovery while authorized gateway access remains available for unpublished products, as documented by Microsoft
- An adapted consumer developer-portal surface at `/apim/portal`: catalog browsing, group-scoped product visibility, subscription sign-up, and a try-it console
- Bearer-token-protected management APIs (local clients stand in for Entra ID client credentials), replay, trace summaries, and the operator console
- Terraform/OpenTofu import plus static compatibility reporting
- OIDC and JWT validation through static JWKS, JWKS endpoints, or `validate-jwt`
- Route-level scope, role, and claim checks
- Client-certificate and proxy-forwarded mTLS validation modes
- Host matching, API version-set routing, and forwarded-header-aware tracing
- Policy scopes evaluated per section as global → product → API → operation, including a `product` management policy scope: a child `<base />` inherits the parent section at that position, omission suppresses the parent section, and a scope with no document leaves the parent unchanged. Workspace APIs add a workspace scope after global (see [WORKSPACES.md](WORKSPACES.md)); product selection is adapted to the local subscription model.
- Load-balanced backend pools with priority/weight members and adapted circuit breakers
- Test-harness controls with no Azure equivalent: `POST /apim/management/reset` returns the gateway to its start-of-process configuration with empty runtime state ([LOCAL-LIFECYCLE.md](LOCAL-LIFECYCLE.md#reset-without-a-restart)), and `/apim/management/faults` injects backend latency, error statuses, connection failures and timeouts with a seeded probability ([FAULT-INJECTION.md](FAULT-INJECTION.md))
- Fifty-six XML policy elements, the rows of `app/policy_catalogue.py`, where each element's sections, scopes and aliases are recorded. Fidelity and adaptations per policy are in the [capability matrix](CAPABILITY-MATRIX.md):
  - structure: `base`, `choose`, `retry`, `limit-concurrency`, `wait`, `include-fragment`
  - request and response shaping: `set-header`, `set-variable`, `set-body`, `set-status`, `set-method`, `set-query-parameter`, `rewrite-uri`, `find-and-replace`, `redirect-content-urls`, `xsl-transform`, `xml-to-json`, `json-to-xml`, `return-response`, `mock-response`
  - access restriction: `check-header`, `ip-filter`, `cors`, `cross-domain`, `rate-limit`, `rate-limit-by-key`, `quota`, `quota-by-key`, `validate-jwt`, `validate-azure-ad-token`, `validate-client-certificate`
  - content validation: `validate-content`, `validate-parameters`, `validate-headers`, `validate-status-code`
  - backend authentication and routing: `authentication-basic`, `authentication-certificate`, `authentication-managed-identity`, `set-backend-service`, `forward-request`, `send-request`, `send-one-way-request`
  - caching: `cache-lookup`, `cache-store`, `cache-lookup-value`, `cache-store-value`, `cache-remove-value`
  - AI gateway (adapted; see [AI-GATEWAY.md](AI-GATEWAY.md)): `llm-token-limit`, `llm-emit-token-metric`, `llm-content-safety`, `llm-semantic-cache-lookup`, `llm-semantic-cache-store`, and the `azure-openai-*` spellings of the token-limit, token-metric and semantic-cache policies
  - logging and messaging: `emit-metric`, `trace`, `log-to-eventhub`, `send-service-bus-message`
- `http-data-source`, the root of a GraphQL HTTP resolver. It is configured on a GraphQL API, not written in an API's policy document ([FIDELITY-CONTRACTS.md](FIDELITY-CONTRACTS.md))
- Curated Azure-Samples/APIM compatibility fixtures with documented supported, adapted, and unsupported cases
- An AI gateway example: a mock OpenAI/Azure OpenAI-shaped LLM backend behind token-limit and token-metric policies, with PTU-first pay-as-you-go spillover; `llm-content-safety` and `llm-semantic-cache-*` as clients of the sibling AI Foundry simulator ([AI-GATEWAY.md](AI-GATEWAY.md))
- A shared-gateway RBAC example: one gateway serving several simulated workload identities, segregated per API by role claims ([examples/shared-gateway](../examples/shared-gateway/README.md))
- An opt-in LocalStack overlay running an AWS-shaped API Gateway beside the simulator for comparison
- Compose-backed direct public, edge HTTP, edge TLS, private/internal, OIDC, MCP, hello starter, todo demo, and OTEL/[LGTM](https://github.com/grafana/docker-otel-lgtm) scenarios

## Currently Deferred

- External cache backends for the `cache-*` policies
- Embeddings and moderation for the `llm-semantic-cache-*` and `llm-content-safety` policies, which the sibling AI Foundry simulator serves (see [ADR 0001](adr/0001-goldilocks-ai-gateway-scope.md))
- Full APIM policy expression compatibility
- Reconstruction of complete revision snapshots from Terraform-imported metadata, arbitrary source-API revision cloning, and broader Azure release infrastructure
- Broader control-plane parity beyond the current local CRUD and inspection surface
- Broader Azure-Samples/APIM fixture coverage beyond the curated set

## Not The Goal

- Full APIM parity across every SKU and management-plane feature
- A complete implementation of the APIM policy language and expression engine
- The full Microsoft developer portal, or real email delivery (the simulator has its own portal at `/apim/portal`, with theming, page editing and a [local email outbox](EMAIL-NOTIFICATIONS.md))
- Production deployment guidance

## Microsoft policies not implemented

The policy parser refuses these elements with `Unsupported policy element`. The names come from the [policy inventory](apim-coverage/inventory-2026-10-03.jsonl) of Microsoft's policy reference, and each was checked against `app.policy.parse_policies_xml`.

- `get-authorization-context` (credential manager)
- `validate-graphql-request` and `validate-odata-request`
- `jsonp` and `proxy`
- `publish-event` (Event Grid), `publish-to-dapr` and `invoke-dapr-binding`
- `cosmosdb-data-source` and `sql-data-source`, the Cosmos DB and Azure SQL GraphQL resolvers; only `http-data-source` resolvers exist
- the Dapr form of `set-backend-service`: its `dapr-*` attributes are accepted but nothing is routed to a Dapr sidecar

The inventory dated 3 October 2026 still lists `validate-azure-ad-token`, `redirect-content-urls`, `set-method`, `json-to-xml`, `xml-to-json`, `wait`, `retry`, `limit-concurrency`, `trace`, `llm-content-safety` and the `llm-semantic-cache-*` policies as candidates. The parser accepts all of them now.
