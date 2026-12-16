# Stacks and examples

Choose a stack, start it, and know what to open. Every command runs from the
repository root. `make prereqs` checks Docker and the optional tools first, and
ends with `Ready for make up` when nothing blocks the default stack. The
[local address guide](LOCAL-ADDRESSES.md) says what each port serves.

For a first visit, `make up` and the [getting-started journey](GETTING-STARTED.md)
are enough. Come back here when you need a different topology or a worked
example.

## Prerequisites

Run `make prereqs` to check for these. It changes nothing, and fails only if
something would stop `make up`.

| Tool | Needed for |
| --- | --- |
| [Docker](https://docs.docker.com/get-started/get-docker/) Engine 25 or later, with Compose and Buildx | Every stack |
| [jq](https://jqlang.org/) | The todo demo's Postman tests |
| [mkcert](https://github.com/FiloSottile/mkcert) and its local CA | The edge, TLS and OTEL stacks |
| [Node.js](https://nodejs.org/) and npm | Tests, frontend checks, and the todo demo's Bruno, Playwright and Postman tests |
| [uv](https://docs.astral.sh/uv/) | Smoke tests, import scripts, lint and tests |

The default images are [Docker Hardened Images](https://docs.docker.com/dhi/)
and need `docker login dhi.io`; [container images](CONTAINER-IMAGES.md) covers
that and the public alternative.

## Choose the right stack

Each row gives the command that starts the stack, where to look afterwards and
when to choose it. Rows are grouped by purpose.

### The default stack

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| Default: gateway, developer portal and operator console | `make up` | [Developer portal](http://localhost:8000/apim/portal), [Manage APIs](http://localhost:8000/apim/console/) | You want to browse products, request keys, try APIs in Scalar and manage the simulator |
| Default with sample data | `APIM_SAMPLE_DATA=true make up` | [Manage APIs](http://localhost:8000/apim/console/) | You want every console page filled in ([what you get](OPERATOR-CONSOLE.md#start-with-sample-data)) |
| Gateway only | `make up-gateway` | [http://localhost:8000](http://localhost:8000) | You want the smallest gateway path |
| Hello starter | `make up-hello` | [http://localhost:8000/api/hello](http://localhost:8000/api/hello) | You want the smallest backend scaffold behind APIM |

### Network shape, TLS and observability

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| Direct public gateway with OTEL | `make up-otel` | [http://localhost:8000](http://localhost:8000), [https://lgtm.apim.127.0.0.1.sslip.io:8443](https://lgtm.apim.127.0.0.1.sslip.io:8443) | You want logs, metrics, and traces immediately |
| Edge HTTP | `make up-edge` | [http://edge.apim.127.0.0.1.sslip.io:8088](http://edge.apim.127.0.0.1.sslip.io:8088) | You want forwarded-header and reverse-proxy behaviour |
| Edge TLS | `make up-tls` | [https://edge.apim.127.0.0.1.sslip.io:9443](https://edge.apim.127.0.0.1.sslip.io:9443) | You want local TLS termination behaviour |
| Private internal stack | `make up-private` | No host gateway port | You want the MCP stack reachable only from the internal compose network |

The edge, TLS and OTEL stacks need [mkcert](https://github.com/FiloSottile/mkcert)
and its local CA. Use `localhost` unless hostnames or certificates are part of
your test.

### Identity and access

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| OIDC example | `make up-oidc` | [http://localhost:8000](http://localhost:8000) | You want JWT plus subscription flows |
| Shared gateway RBAC example | `make up-shared` | [http://localhost:8000](http://localhost:8000) | You want one gateway shared by several workload identities, segregated by role |
| New Azure instance | `make -C examples/new-instance up` | [http://localhost:8000/echo/resource](http://localhost:8000/echo/resource), [Developer portal](http://localhost:8000/apim/portal) | You want a new instance's Echo API, Starter and Unlimited products and built-in groups to follow Microsoft's hands-on lab ([guide](../examples/new-instance/README.md)) |
| Workspaces | `APIM_CONFIG_SOURCE_PATH=/app/examples/workspaces/apim.json make up` | [http://localhost:8000](http://localhost:8000) and `http://orders-gw.gateway.localhost:8000` | You want team-owned workspaces with their own policy scope and gateway, as in APIM Premium v2 ([guide](WORKSPACES.md)) |

The OIDC and shared gateway stacks run a demo [Keycloak](https://www.keycloak.org/)
on `http://localhost:8180`. Its passwords are public, so do not expose or
port-forward it.

### Gateway topologies

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| Management gateway | `make up-management-gateway` | [http://localhost:8000](http://localhost:8000) routes to [http://localhost:8001](http://localhost:8001) | You want a self-hosted gateway topology: one instance routes, a second serves ([guide](MANAGEMENT-GATEWAY.md)) |
| Self-hosted gateway | `make -C examples/self-hosted-gateway verify` | [http://localhost:8001](http://localhost:8001) | You want local data-plane traffic, managed configuration pull, API-to-gateway assignment and last-known-good behaviour ([guide](SELF-HOSTED-GATEWAY.md)) |
| Regional gateways | `make -C examples/regional-gateways up` | [http://localhost:8000](http://localhost:8000) (global), `:8001` West Europe, `:8002` East US | You want multi-region gateways: `context.Deployment.Region` routing, `retry` backend failover and regional outage failover ([guide](../examples/regional-gateways/README.md)) |

### Demos and protocol examples

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| Todo demo with OTEL | `make up-todo-otel` | [http://localhost:3000](http://localhost:3000) | You want the richest browser-backed teaching flow |
| BFF pattern demo | `make -C examples/bff up` / `make -C examples/bff up-series` | [http://localhost:8000](http://localhost:8000) | You want web/mobile BFFs and an optional second APIM hop |
| MCP example | `make up-mcp` | [http://localhost:8000/mcp](http://localhost:8000/mcp) | You want an MCP server behind APIM |
| AI gateway example | `make up-ai` | [http://localhost:8000](http://localhost:8000) | You want an LLM backend behind token-limit and token-metric policies |
| AI Foundry integration | `make up-ai-foundry` | [http://localhost:8000](http://localhost:8000) | You want the gateway fronting the sibling AI Foundry simulator (semantic cache, content safety) |
| AWS API Gateway comparison | `make up-aws` | [http://localhost:4566](http://localhost:4566) | You want an AWS-shaped gateway beside the simulator for comparison |

### Many at once

| Scenario | Start command | Entry point | Use when |
| --- | --- | --- | --- |
| Many stacks at once | `make up-all` | Its own ports for each stack; `make up-all` prints each slot | You want every root stack except AI Foundry, AWS and management gateway ([details](#run-many-stacks-at-once)) |

Run `make` for a short menu, `make help-all` for every command, and
`make examples` to choose a demo.

## Run many stacks at once

Use `STACK_SLOT` to run an isolated copy of a stack, with its own ports and
Compose project name:

```bash
STACK_SLOT=1 make up-oidc
STACK_SLOT=1 make smoke-oidc
```

Each slot shifts the published host ports by `100`, so slot `1` moves the
default gateway from `8000` to `8100`, Grafana from `8443` to `8543`, Keycloak
from `8180` to `8280`, and the todo frontend from `3000` to `3100`.

If you prefer a raw offset, use `PORT_OFFSET` directly:

```bash
PORT_OFFSET=200 make up
```

To start most of the root stacks, each in its own slot, and later stop them:

```bash
make up-all
make down-all
```

`make up-all` prints the slot of each stack as it starts. It leaves out the AI
Foundry, AWS and management gateway stacks, and the demos with their own
Makefiles; `make examples` lists those. Use `STACK_SLOT` to run the pattern labs
beside other examples too. The [APIOps tutorial](APIOPS.md) uses two slots to
promote an API between gateways.

## Smallest path

To start only the gateway and mock backend:

```bash
make up-gateway
curl http://localhost:8000/apim/health
curl http://localhost:8000/api/echo
```

The health call answers `200` with a small JSON body, and the echo call returns
the mock backend's reply.

## Choosing the base URL

Use the gateway URL that matches where your application is running:

- for the edge HTTP stack, use `http://edge.apim.127.0.0.1.sslip.io:8088`
- for the edge TLS stack, use `https://edge.apim.127.0.0.1.sslip.io:9443`
- from another container on the same compose network, use `http://apim-simulator:8000`
- from the local machine, use `http://localhost:8000`

To check reachability and startup first:

```bash
curl -i http://localhost:8000/status-0123456789abcdef
curl http://localhost:8000/apim/startup
```

The first is Azure's own health address and answers an empty `200`.
`/apim/health` gives the same answer as JSON. See
[what port 8000 serves](LOCAL-ADDRESSES.md#what-port-8000-serves).

## Examples

### Hello starter

The smallest checked-in backend scaffold behind APIM:

```bash
make up-hello
make smoke-hello
```

Additional starter modes:

```bash
make up-hello-subscription
SMOKE_HELLO_MODE=subscription make smoke-hello

make up-hello-oidc
SMOKE_HELLO_MODE=oidc-jwt make smoke-hello

make up-hello-oidc-subscription
SMOKE_HELLO_MODE=oidc-subscription make smoke-hello

make up-hello-otel
make smoke-hello
make verify-hello-otel
```

### Todo demo

A browser-backed APIM demo with an [Astro](https://astro.build/) frontend and
[FastAPI](https://fastapi.tiangolo.com/) backend. The tests use
[Bruno](https://www.usebruno.com/), [Playwright](https://playwright.dev/) and
[Postman](https://www.postman.com/); the HAR capture opens in
[Proxyman](https://proxyman.com/). The Bruno, Playwright and Postman tests need
Node.js and npm, and the Postman tests need [jq](https://jqlang.org/).

For the most complete end-to-end flow, start it with OTEL, run the smoke and
telemetry checks, then open the app and the Grafana dashboard:

```bash
make up-todo-otel
make smoke-todo
make verify-todo-otel
```

- [http://localhost:3000](http://localhost:3000)
- [https://lgtm.apim.127.0.0.1.sslip.io:8443/d/apim-simulator-overview/apim-simulator-overview](https://lgtm.apim.127.0.0.1.sslip.io:8443/d/apim-simulator-overview/apim-simulator-overview)

Without telemetry, and with the client suites:

```bash
make up-todo
make smoke-todo
make test-todo-e2e
make test-todo-bruno
make test-todo-postman
make export-todo-har
```

Client artifacts live under:

- [examples/todo-app/api-clients/bruno/](../examples/todo-app/api-clients/bruno/)
- [examples/todo-app/api-clients/postman/](../examples/todo-app/api-clients/postman/)
- `examples/todo-app/api-clients/proxyman/` (HAR capture, generated by `make export-todo-har`)

The [API client guide](API-CLIENT-GUIDE.md) covers the Bruno and Postman workflows.

### AWS API Gateway migration starter

A stage-style local APIM shape for migration-oriented work:

```bash
HELLO_APIM_CONFIG_PATH=/app/examples/migrating-from-aws-api-gateway/apim.http-api.json make up-hello
curl -H "Ocp-Apim-Subscription-Key: aws-migration-demo-key" http://localhost:8000/prod/hello
```

The [AWS mapping guide](MIGRATING-FROM-AWS-API-GATEWAY.md) explains the
translation. For a side-by-side comparison with an AWS-shaped gateway, use
`make up-aws` from the table above.

### AI gateway example

A mock OpenAI/Azure OpenAI-shaped LLM backend behind `llm-token-limit` and
`llm-emit-token-metric` policies:

```bash
make up-ai
make smoke-ai
```

See [AI-GATEWAY.md](AI-GATEWAY.md) for the policy semantics and the Kong/NGINX
comparison.

### AI Foundry integration

The same policies in front of the sibling
[aifoundry-simulator](https://github.com/nickromney/aifoundry-simulator) instead
of the mock LLM backend. It adds model deployments with semantic caching and
content filtering, and an Azure AI Content Safety API. Run `make up` in its
checkout first, which creates the shared `aifoundry` Docker network, then:

```bash
make up-ai-foundry
make smoke-ai-foundry
```

See the "Fronting the sibling AI Foundry simulator" section of
[AI-GATEWAY.md](AI-GATEWAY.md).

To run both simulators with [Langfuse](https://langfuse.com/) on a local
[kind](https://kind.sigs.k8s.io/) cluster, see
[langfuse-apim-foundry](https://github.com/nickromney/langfuse-apim-foundry).

### Backends for Frontends demo

A small Python demo with separate web/mobile BFF containers and a shared catalog
backend:

```bash
make -C examples/bff up
make -C examples/bff smoke
make -C examples/bff down
```

Use `make -C examples/bff up-series` to put an internal APIM simulator between
the BFFs and backend. See [examples/bff/README.md](../examples/bff/README.md)
for scope, topology and verification.

### Architecture pattern labs

Run gateway routing, offloading, aggregation and gatekeeper scenarios with
private local Docker backends:

```bash
make -C examples/architecture-patterns up
make -C examples/architecture-patterns smoke
make -C examples/architecture-patterns down
```

Domain translation, tenant deployment stamps and backend bulkheads have a
separate lab at [examples/architecture-patterns-extra](../examples/architecture-patterns-extra)
with the same targets. These labs provision no Azure infrastructure. See the
[pattern inventory](ARCHITECTURE-PATTERNS.md) for Microsoft's APIM
responsibilities, local coverage and Azure-only limits.

### Shared gateway RBAC example

One gateway shared by several simulated AKS workload identities
([Keycloak](https://www.keycloak.org/) client-credentials clients), segregated
per API by role claims:

```bash
make up-shared
make smoke-shared
```

See [examples/shared-gateway/README.md](../examples/shared-gateway/README.md).

### MCP example

A minimal streamable HTTP MCP server behind APIM:

```bash
make up-mcp
make smoke-mcp
```

The example also limits which tools a caller can use. The `mcp-demo-key`
subscription lists and calls both tools; `mcp-math-demo-key` lists only
`add_numbers`, and a call to `uppercase` returns a JSON-RPC error. See
[examples/mcp/README.md](../examples/mcp/README.md).

### Labs that go further

- The [security lab](../examples/apim-security/README.md) exercises real local
  TLS/mTLS, signed scoped identities, encrypted configuration and recovery,
  outbound restrictions, WAF/request limits, governance locks, durable audit and
  gateway failover. Run `make -C examples/apim-security up` followed by
  `make -C examples/apim-security verify`.
- The [policy guide lab](../examples/apim-policies/README.md) exercises
  thirteen Microsoft policy guides with a separate Compose pub/sub and
  secret-store container.
- The [Azure comparison lab](../examples/azure-validation/README.md) deploys
  isolated policy fixtures to a real APIM and compares their outcomes with the
  simulator. It is optional, runs in Azure and can incur charges; its dated
  reports distinguish live matches from cases blocked by Azure Policy.
- The [portal lab](../examples/portal/README.md) is the reproducible browser lab
  for the developer portal ([Scalar notes](SCALAR-PORTAL.md)).
