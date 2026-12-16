# Local APIM Simulator

Test Azure API Management (APIM) policies, products and subscription keys on your own machine, before you deploy them. One command starts a gateway, an operator console and a developer portal. You need Docker, but no Azure account.

**Unofficial project. Not affiliated with, endorsed by, or supported by Microsoft.** Azure and Azure API Management are Microsoft product names. This is not Microsoft's APIM service or its self-hosted gateway.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/console-overview-dark.png">
  <img src="docs/images/console-overview-light.png" alt="The operator console's Overview page, with counts of APIs, products and subscriptions.">
</picture>

## Why use it

A policy change on a real APIM service takes a deployment to try, and a mistake is seen by everyone who shares the service. Here you save a policy, send a call and read the trace within seconds, and nobody else is affected.

| You want to | Here you can |
| --- | --- |
| Check a policy before deploying it | Paste the XML, send a call, and see each step the gateway took |
| See why a call was refused | Read the gateway's answer, in the wording Azure uses, and the trace |
| Test a client against your gateway's rules | Point it at `http://localhost:8000` with a demo key or token |
| Learn APIM | Follow the [tutorials](docs/tutorials/apim-get-started/README.md) without a subscription or a bill |
| Run gateway tests in a pipeline | Start it with Docker Compose, and [reset it](docs/LOCAL-LIFECYCLE.md#reset-without-a-restart) between tests |

## What it does

| Area | What works locally |
| --- | --- |
| Policies | 56 policy elements, with Azure's scope order, `<base />`, `on-error` and a subset of C# expressions ([list](docs/SCOPE.md#supported-now)) |
| Access | Subscription keys, JWT and OIDC, scopes, roles and claims, client certificates |
| Products and the portal | Products, approval, terms, users and groups, and a developer portal where consumers request keys and try APIs |
| API lifecycle | OpenAPI import, revisions, versions, named values, backends and backend pools, policy fragments, [workspaces](docs/WORKSPACES.md) |
| Debugging | A trace of each test call, request replay, logs, metrics, and [faults on demand](docs/FAULT-INJECTION.md) |
| AI gateway | Token limits and token metrics in front of a mock model ([guide](docs/AI-GATEWAY.md)) |
| Automation | A management API, the [`apimsim` command line](docs/MANAGEMENT-API.md), and [Terraform and OpenTofu import](docs/IMPORT-AND-COMPATIBILITY.md) |

## What it does not do

A policy that works here is worth deploying to a test service. It is not proof that it will work in Azure. These are the differences most likely to catch you out; the [scope](docs/SCOPE.md), [fidelity contracts](docs/FIDELITY-CONTRACTS.md) and [capability matrix](docs/CAPABILITY-MATRIX.md) have the rest.

### Not there at all

| Gap | What you will notice |
| --- | --- |
| Policies: `get-authorization-context`, `validate-graphql-request`, `validate-odata-request`, `jsonp`, `proxy`, `publish-event`, the Dapr policies, and the Cosmos DB and Azure SQL resolvers | The policy is refused with `Unsupported policy element` |
| The full C# expression language | An expression outside the subset is refused or fails, and the message says `unsupported` |
| WebSocket and gRPC APIs | They cannot be added |
| An external cache | `cache-*` policies use the gateway's own memory only |
| Azure Resource Manager | The management API is shaped like APIM's, but the Azure CLI, SDKs and ARM or Bicep deployments cannot target it |

### There, but different from Azure

| Area | In Azure | Here |
| --- | --- | --- |
| Rate limits, quotas and cache | Shared across a service's gateways, approximately | Exact, in one process, and lost on restart |
| Managed identity and Entra ID | Real tokens | Locally signed stand-ins |
| Key Vault and certificates | Read from your vault and certificate store | Read from local settings and files |
| Event Hubs and Service Bus policies | Send to Azure | Send to a local HTTP stand-in |
| Backend certificates | Not checked for a backend given only as a URL | Always checked, so a self-signed backend fails |
| Developer portal and console | Microsoft's | This project's own, with a different layout |

### Not checked against a real service

- policies at product scope, and everything about workspaces, which follow Microsoft's documentation only
- tiers other than Developer, the tier the recordings come from

### What no local tool can tell you

Throughput, latency, scaling, availability, virtual networks, custom domains and cost all need a real service. Don't use this as a production gateway.

### How close is the rest?

Azure's behaviour was recorded from a live Developer-tier service in December 2026, and the [recordings](tests/fixtures/azure_capture/README.md) are replayed as tests. They cover policy placement, error bodies, throttling, caching, backends, expressions, timing and what Azure refuses to save. Where Azure and Microsoft's documentation disagree, the simulator follows Azure. Differences already known are listed in the tests, so a new one fails.

## What it looks like

Every picture is of the sample-data stack in [Try it](#try-it). They follow your GitHub theme, as the pages themselves follow your system's.

**Edit a policy.** Change the XML for one API, one operation or the whole gateway.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/console-policy-dark.png">
  <img src="docs/images/console-policy-light.png" alt="The Design tab of a Pets operation, showing its policy XML.">
</picture>

**Test a call.** Pick an operation and a key, send it, and read what the gateway did under the answer.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/console-test-dark.png">
  <img src="docs/images/console-test-light.png" alt="The operator console's Test tab: a call to the Pets API answered 200, with the timeline of what the gateway did.">
</picture>

**See a refusal.** The same call without a key is refused, as Azure would refuse it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/console-test-refused-dark.png">
  <img src="docs/images/console-test-refused-light.png" alt="The Test tab after a call with no subscription key, answered 401.">
</picture>

**Follow a call.** The trace shows each policy that ran and where the call went.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/console-trace-dark.png">
  <img src="docs/images/console-trace-light.png" alt="One request trace, with its timeline of inbound, backend and outbound steps.">
</picture>

**Give consumers a portal.** They find APIs, request keys and try calls in the browser.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/portal-dark.png">
  <img src="docs/images/portal-light.png" alt="The developer portal, with its product catalogue and a developer's subscriptions.">
</picture>

More: [calls and errors over time](docs/OPERATOR-CONSOLE.md#analytics-metrics-and-logs), and [trying an API in the portal](docs/SCALAR-PORTAL.md).

## Try it

You need [Docker](https://docs.docker.com/get-started/get-docker/) Engine 25 or later with Compose, `make`, and a free port 8000. The default images need one free sign-in, `docker login dhi.io`; or [use public images](docs/CONTAINER-IMAGES.md#use-public-images-instead).

### 1. Start it

```bash
git clone https://github.com/nickromney/apim-simulator.git
cd apim-simulator
make prereqs
APIM_SAMPLE_DATA=true make up
```

`make prereqs` ends with `Ready for make up`, or prints a fix for each problem. `make up` ends with a `Ready:` line. The first build downloads images, so it takes a few minutes.

This starts two containers: the gateway, which also serves the console and portal, and a mock backend. Sample APIs, users and keys are already there.

### 2. Call an API without a key

```bash
curl http://localhost:8000/pets/1
```

The gateway refuses it with `401`:

```text
{ "statusCode": 401, "message": "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API." }
```

### 3. Call it with a key

```bash
curl -H 'Ocp-Apim-Subscription-Key: mobile-app-sample-key' http://localhost:8000/pets/1
```

Now the backend answers with `200`:

```text
{"id": 1, "name": "local-cat", "photoUrls": [], "status": "pending", "tags": [{"id": 1, "name": "cat"}]}
```

### 4. See a policy at work

The Returns API has a policy that adds a header to every response:

```bash
curl -i http://localhost:8000/returns/7
```

Look for `x-returns-window: 30 days`. The backend never sent it. The partner key is on a plan with a limit of 10 calls a minute, so this ends in `429`:

```bash
for i in $(seq 1 11); do curl -s -o /dev/null -w '%{http_code}\n' -H 'Ocp-Apim-Subscription-Key: partner-site-sample-key' http://localhost:8000/pets/1; done
```

The sample traffic uses that key too, so you may see `429` sooner.

### 5. Find out why

Open the [operator console](http://localhost:8000/apim/console/). It signs in by itself.

1. Choose **APIs**, then **Pets**, then **Test**.
2. Pick an operation and a saved key, and choose **Send request**.
3. Read the timeline under the response: the policies that ran, and the backend that was called.

### 6. Use your own API

[Put your own API behind the gateway](docs/YOUR-OWN-API.md): point it at a service on your machine, require a key, add a policy, trace a call, and save your work for next time.

### 7. Stop

```bash
make down
```

Edits made in the console are lost when the gateway stops, so [save them first](docs/LOCAL-LIFECYCLE.md#save-edits-before-stopping).

## How it fits together

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/dark.svg">
  <img src="diagrams/light.svg" alt="The operator console, the developer portal and your app all call the gateway on localhost:8000, which forwards API calls to a mock backend.">
</picture>

| Address | What it is |
| --- | --- |
| `http://localhost:8000` | The gateway. Your apps call APIs here. |
| `http://localhost:8000/apim/console/` | The operator console, for managing APIs |
| `http://localhost:8000/apim/portal` | The developer portal, for people who use your APIs |

## Other stacks

| You want | Run |
| --- | --- |
| A browser app calling an API through the gateway | `make up-todo`, then open `http://localhost:3000` |
| Bearer tokens from a real identity provider | `make up-oidc` |
| Logs, metrics and traces in Grafana | `make up-otel` |
| HTTPS in front of the gateway | `make up-tls` |
| The smallest backend to copy for your own | `make up-hello` |
| An AI model behind token limits | `make up-ai` |

There are many more, and you can run several at once: see [stacks and examples](docs/STACKS.md).

## If something goes wrong

| Symptom | Fix |
| --- | --- |
| `make up` fails | Run `make prereqs`; it names the cause and the fix |
| An image download is refused | Run `docker login dhi.io`, or [use public images](docs/CONTAINER-IMAGES.md#use-public-images-instead) |
| Port 8000 is in use | Use another: `STACK_SLOT=1 make up` serves `http://localhost:8100` |
| Your edits have gone | The gateway restarted. [Save them](docs/LOCAL-LIFECYCLE.md#save-edits-before-stopping) next time |
| A call has no trace | Send it from the console's **Test** tab, or [with a debug token](docs/MANAGEMENT-API.md#trace-a-call-from-a-terminal) |

## Keep it local

Don't expose any of these stacks to the internet. The passwords, secrets and keys in this repository are public, and are there only for local examples. That includes the demo [Keycloak](https://www.keycloak.org/) server on `http://localhost:8180`.

## Read more

- **Learn:** [getting started in 15 minutes](docs/GETTING-STARTED.md), [APIs before APIM](docs/API-BASICS.md), [APIM tutorials](docs/tutorials/apim-get-started/README.md), [training guide](docs/APIM-TRAINING-GUIDE.md), [first-day checklist](docs/FIRST-DAY-APIM-CHECKLIST.md), [Azure terms in this repository](docs/AZURE-APIM-TERM-MAP.md)
- **Use:** [operator console](docs/OPERATOR-CONSOLE.md), [developer portal](docs/SCALAR-PORTAL.md), [management API and command line](docs/MANAGEMENT-API.md), [promoting APIs with Git](docs/APIOPS.md), [Bruno and Postman](docs/API-CLIENT-GUIDE.md), [building a new API](docs/APIM-STARTER-RECIPE.md), [addresses and ports](docs/LOCAL-ADDRESSES.md)
- **Compare:** [scope](docs/SCOPE.md), [fidelity contracts](docs/FIDELITY-CONTRACTS.md), [capability matrix](docs/CAPABILITY-MATRIX.md), [comparing with your own Azure service](examples/azure-validation/README.md), which can cost money, [moving from AWS API Gateway](docs/MIGRATING-FROM-AWS-API-GATEWAY.md)
- **Work on it:** [contributing](CONTRIBUTING.md), [team playbook](docs/APIM-TEAM-PLAYBOOK.md), [operating model for coding agents](docs/AGENT-SYSTEM.md), [management surfaces](docs/APIM-SDK-SURFACE-GUIDE.md), [decisions](docs/adr/), [lessons from Microsoft's emulators](docs/EMULATOR-DESIGN.md), [what's next](docs/NEXT-FEATURES.md)

Found a defect? Report it in the [issue tracker](https://github.com/nickromney/apim-simulator/issues). The licence is in [LICENSE.md](LICENSE.md).
