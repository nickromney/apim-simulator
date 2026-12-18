# APIM fidelity contracts

Additional verified subsets: [Postman collection export](POSTMAN-EXPORT.md),
[set-method policy](SET-METHOD.md), [retry policy](RETRY-POLICY.md) and
[XML and JSON transforms](XML-JSON-TRANSFORMS.md). Their owner tests and primary references are
listed in `contracts/contract_matrix.yml`.

This project implements a narrow, testable subset of Azure API Management. A
feature contract describes the observable behaviour that the simulator promises
for that subset. It does not imply parity with every APIM tier, policy option,
management API, or Azure-hosted dependency.

## Status vocabulary

Every new contract in this document and in `contracts/contract_matrix.yml`
uses one of these statuses:

| Status | Promise |
| --- | --- |
| `supported` | The named subset follows the Microsoft Learn behaviour reference. Inputs outside the named subset are rejected or explicitly excluded. The contract is backed by a local regression and a cited Microsoft reference. |
| `adapted` | The feature is useful locally, but one or more observable details intentionally differ from APIM. The difference is stated in the contract and must be covered by a local regression. |
| `unsupported` | The feature is outside the project. It must not be implied by a neighboring supported feature; where it reaches a parser or importer, rejection is preferred to silent approximation. |

The older capability matrix uses `Yes`, `Partial`, and `No` for historical
readability. `Yes` means an implemented subset; `Partial` means an incomplete
bounded capability and is not a fidelity verification; `No` means unsupported.
The contract matrix also retains legacy `partial` entries while owners migrate;
those entries are incomplete bounded capabilities, not verified contracts. New
contracts use the vocabulary above. A passing simulator test is evidence of the
local behaviour; it is not evidence that Azure behaves the same way unless the
test is also compared with an official reference or an Azure fixture.

## Contract shape

Each contract records five things:

1. **Inputs and defaults**: accepted fields, default values, and supported
   versions or policy attributes.
2. **Order and observable result**: scope order, request processing order,
   response status/body/headers, and management projection.
3. **Errors and exclusions**: invalid inputs, unsupported options, and known
   local adaptations.
4. **Evidence**: a Microsoft Learn reference plus the local owner test or
   fixture named in `contract_matrix.yml`.
5. **Confidence**: `verified-subset` means the named behaviour has local tests
   and a documentation-backed contract; `planned` means implementation work is
   still required.

## Products, publication, and subscriptions — verified subset

**Contract.** Product publication controls developer-portal discovery. It does
not invalidate subscription keys and does not deny an otherwise authorized
product-context gateway call. A valid product subscription is evaluated against
the API association and product policies whether the product is published or
not. API-scoped, all-APIs, and service-scoped subscriptions authorize without a
product context and therefore do not run product-scope policy.

**Inputs and defaults.** A product has `state: published | not_published`,
`require_subscription`, `approval_required`, and an API association. Products
authored without a state default to `published` for backwards-compatible local
configuration. Subscription keys use the configured API header/query names,
whose APIM defaults are `Ocp-Apim-Subscription-Key` and `subscription-key`; the
header wins when both are present. Only `active` subscriptions authenticate.

**Order and result.** Portal catalog filtering happens before portal sign-up:
an unpublished product is absent from discovery. Gateway authorization checks
subscription state, scope, API association, and product association; it does
not check `published` as an authorization gate. A product-scoped valid key
selects that product context. An open product can serve a request without a
key, while a key still supplies subscription context when present.

Products were recorded from a live gateway on 2026-12-17 and are replayed by
`tests/test_live_products.py` and `tests/test_live_subscription_keys.py`. The simulator follows the gateway where it differs
from Microsoft's documentation:

| Microsoft's page says | A live gateway did (2026-12-17) | The simulator |
| --- | --- | --- |
| With an open product on an API that requires a subscription, a key for some other product or API is [denied](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions) | Ignored the key, whether it was for another product or another API, suspended or unknown, and served the call in the open product's context | Does the same |
| (Not mentioned) the name and ID of a key that does not cover the API | `context.Subscription` is still that key's, also in the on-error section of the 401. It is null for a suspended or unknown key | Does the same |
| (Not mentioned) a [`cors`](https://learn.microsoft.com/en-us/azure/api-management/cors-policy) policy on an open product, and a preflight with no key | The open product's policy answered the preflight | Does the same |

**Errors and exclusions.** Invalid, inactive, missing, or wrongly scoped keys
use the simulator's APIM-shaped 401 envelope. Portal sign-up can produce
`submitted` subscriptions when approval is required; the local portal identity
and email/notification flows are adapted. Group, user, all-APIs, and service
subscription behaviour is limited to the local configuration model.

**Evidence.** [Subscriptions in APIM](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions),
[create and publish a product](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-add-products),
and the portal visibility regression in `tests/test_portal.py`. Confidence:
`verified-subset`.

## OpenAPI import — verified subset

**Contract.** The importer implements a bounded, documentation-backed projection for
OpenAPI 2 JSON, OpenAPI 3.0.x (through 3.0.4) and OpenAPI 3.1. Microsoft's import
restrictions stop at 3.0.3, but a live service imported one document the same way
as 3.0.3, 3.0.4 and 3.1.0. Schemas are held to the 3.0 dialect: a 3.1-only keyword
is not given its 3.1 meaning. The same projection is used by the
management import endpoint and Terraform/OpenTofu import.

**Inputs and defaults.** Accept inline or linked documents within the local
management/import surface. Select the first HTTPS `servers` URL; if none exists,
the upstream base URL is empty. Keep the case of an `operationId` (Learn says it is
lowered; a live service does not), replace runs of non-alphanumeric characters with a dash, trim dashes, and keep
the documented length/deduplication behaviour. If `operationId` is absent,
derive it from method and path. Import `summary` as the display name, limited
to 300 characters, falling back to the operation ID, then to the path and method
(`/pets/{id} - DELETE`). It also stands in for a missing description. By default, translate
required query parameters into operation template parameters, where alone they
are then declared. GET, HEAD, and
OPTIONS request bodies are discarded.

Scalar parameter formats and numeric minimum/maximum constraints are retained
in API-scoped schemas. Query arrays support OpenAPI 3 `style: form`,
`explode: true` and Swagger 2 `collectionFormat: multi`; repeated query values
are forwarded unchanged and parameter validation coerces and checks every item.
Path/header arrays and other array encodings remain unsupported. Swagger form
and file parameters are projected into request representations' `form_parameters`;
file metadata uses a binary string schema. HTTP bodies are forwarded as received;
form decoding or form-field validation requires authored policy.

**Order and result.** Validate the document and URL templates, project API
metadata, operations, parameters, representations/examples, and API-scoped
schemas, then replace unmatched operations on update. On reimport, an operation always takes the
ID the document gives it. It keeps the policy of the existing operation with that
ID, ignoring case, or else of the one with the same method and source path,
independent of translated query parameters. An operation with no `operationId`
whose path has moved loses its policy. Management
projection and runtime routing must see the same imported metadata.

Inline request/response and parameter schemas are preserved under deterministic
generated API-scope schema IDs, with their internal references intact. This is
a local adaptation to Azure's documented restriction on inline operation
schemas. As on a live service, a `default` response on its own is stored as 200;
beside others it is stored as 400 and 500, where the document does not declare
them. Swagger form metadata projection
is also a local adaptation beyond Azure's documented unsupported form parameters.

**Errors and exclusions.** Reject unsupported versions, external
`$ref` files, recursive definitions, operation-level `servers`, object or
referenced parameter schemas, nested/non-query parameter arrays, unsupported
serialization, unprojected scalar parameter constraints, component request bodies/responses/
headers/examples, response status keys other than numeric or `default`, OpenAPI 3 TRACE operations,
callbacks, templated server URLs, `x-ms-paths`, and
documents over the documented inline size limit. Do not infer OpenAPI security
definitions as gateway authentication. Exact Azure error text is not promised
unless documented.

**Evidence.** [APIM API import restrictions](https://learn.microsoft.com/en-us/azure/api-management/api-management-api-import-restrictions).
Confidence: `verified-subset`. Local evidence includes `tests/test_openapi_import.py`,
`tests/test_openapi_workflows.py`, and `tests/test_import_mock_contract.py`.
`tests/test_live_apim_import.py` replays documents imported into a live service on
2026-12-08. Explicit local HTTP
backend overrides are a simulator adaptation. Unmodified snapshots of both
Microsoft tutorial Petstore specifications are covered by `tests/test_petstore_import.py`,
including management import, routing, repeated query arrays, constraint validation,
and default responses.

## Policy expressions and policy scopes — verified subset

**Contract.** Policy XML is evaluated in the scope order global → workspace →
product → API → operation; the workspace scope applies to workspace APIs only
([WORKSPACES.md](WORKSPACES.md)). At each section, a child `<base />` inserts the parent section at
that position. An explicit section without `<base />` suppresses the parent
section; an omitted section inherits the parent in the simulator's documented
subset. Product selection follows local subscription context. The effective-policy inspection endpoint expands
fragments and applies the same inheritance rules. Product context is explicit;
omitting it represents an API/all-APIs/service subscription. Other named-value
placeholders remain authored in the inspection view.

**Inputs and defaults.** Supported expressions are a focused C#-style subset:
single `@(...)` expressions, multi-statement `@{...}` blocks with explicit
returns, local declarations, assignment, `if`/`else`, ternaries, `??`, numeric
casts, selected `Convert`/`Math`/`DateTime` members, interpolation,
selected request/response/variable members, selected string/dictionary
members, and `JObject` body conversion. Request and response body reads follow
APIM's consuming default and `preserveContent` behaviour for the supported types.

**Order and result.** Policy elements execute in XML order within a section;
`<base />` is replaced in place. Errors enter the supported `on-error` path
with the local `context.LastError` projection. Request/response headers and
query collections preserve repeated values in the local context.

**Errors and exclusions.** Unsupported C# 7 syntax, .NET types/methods, and
context members are rejected or reported as unsupported. Exact exception text
is only promised where Microsoft documents it. Complete C# 7/.NET
compatibility and unmodeled APIM gateway context are unsupported. Workspace
policy placement has no live recording: the capture tier had no workspaces
(`tests/fixtures/azure_capture/README.md`).

**Evidence.** [Policy expressions](https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions),
[policy scopes](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-policies),
and [set/edit policies](https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies).
Confidence: `verified-subset`.

## Revisions and releases — local snapshot contract

**Contract.** Management-created revisions own independent API definitions,
operations, schemas, routing and policies. Ordinary requests use the current
API; `;rev=N` after the API suffix selects a saved revision. Version sets and
revisions remain distinct concepts.

**Inputs and defaults.** Every API has a current revision, as on Azure. An API
that lists none, whether from a configuration file, an import or a management
save, gets online revision 1, or the number in its `revision` field. When a
configuration loads, the current revision's snapshot is taken from the API
itself. Creating another revision clones the
current definition and defaults to online and noncurrent. Revision PUT accepts
an optional partial `definition` update. Release PUT selects a revision and
optionally records notes.

**Order and result.** Direct current-API and operation edits synchronize its
snapshot. Explicit revision requests retain service-level policy context and
use only that revision's operations. Header/query version selectors disambiguate
APIs sharing a suffix. Making a revision current or creating its release selects
that snapshot for ordinary requests. Release notes appear in the local consumer
portal's change log.

**Errors and exclusions.** Offline and unknown revisions return 404. Invalid
snapshot data or policy XML returns 400. Noncurrent revisions reject changes to
the supported immutable API fields documented by Microsoft. Terraform-imported
revision metadata without complete snapshots does not reconstruct independent
runtime definitions; arbitrary source-API cloning, Azure control-plane resource
IDs, ETags, timestamps and full Azure portal publication infrastructure remain
outside this local contract.

**Evidence.** [APIM revisions](https://learn.microsoft.com/en-us/azure/api-management/api-management-revisions).
Focused gateway tests cover isolation, promotion, offline access, direct-current
edits and shared-path versions. The paired browser journey is recorded in
[portal UI pass](portal-ui-pass.md). Confidence: `verified-subset` for local
snapshots; imported revision metadata remains `adapted`.

## Certificates and cloud identity — verified local subset

**Contract.** Client certificate identity comes from actual TLS or an attested
TLS terminator. Configured identity claims use AND within one identity and OR
across identities. A local CA and signed CRL provide chain, validity and
revocation checks. The `validate-client-certificate` XML policy implements its
validation flags, identity selectors and ignore-error behaviour; it is restricted
to inbound. Revocation checking requires a configured current signed local CRL.

**Inputs and defaults.** Trusted proxy CIDRs refer to real socket peers;
untrusted forwarded certificate markers cannot establish identity. Backend
certificate/key files and stored certificate IDs/thumbprints select real mTLS
transports. Stored certificates may reference signed local vault PKCS#12
secrets; fetched bundles are bounded and loaded through mode0600 temporary PEM
files removed immediately after SSLContext loading. Changes to credential files
or vault bundle digests create a new connection pool. Retired pools close after
active response streams finish, and the reusable cache is bounded. Callout
certificate selections do not alter the main backend's certificate. File-based
certificate selection does not implement inline PKCS#12 policy bodies.

**Order and result.** Certificate checks run before inbound execution and
policy checks run in inbound order. Workload identity defaults to signed RS256
credentials with issuer/audience/identity/lifetime validation and explicit
resource grants. Local vault requests support signed identity and mTLS; gateway
requests snapshot secret resolutions, then subsequent requests see rotations.
OIDC JWKS and vault requests share the outbound firewall with backend/callout
traffic. Cipher protocol defaults require TLS 1.2 or newer.

**Local adaptations.** CA/CRL files and a signed local issuer reproduce the
security outcomes without requiring external services. They are local trust
infrastructure rather than Microsoft Entra credentials or an Azure certificate
store. Teaching examples must explicitly enable simulated certificate headers,
backend marker authentication, opaque workload tokens, or supplied forwarding
headers. Those adaptations default to disabled. See
[network and TLS details](security/network-tls.md) for settings and boundaries.

**Evidence.** [authentication-certificate](https://learn.microsoft.com/en-us/azure/api-management/authentication-certificate-policy),
[managed identity](https://learn.microsoft.com/en-us/azure/api-management/authentication-managed-identity-policy),
[validate-client-certificate](https://learn.microsoft.com/en-us/azure/api-management/validate-client-certificate-policy),
and [custom CA certificates](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-ca-certificates).
`tests/test_network_certificate_security.py` verifies real TLS handshakes,
negative trust/expiry/revocation/protocol cases, signed JWT rejection, private
socket peers, firewall bypass attempts, and credential/secret rotation.
Confidence: `verified-subset` for local trust outcomes; cloud issuer/provisioning
steps use the explicit local adapters above.

## Cache, throttling, backend pools, and AI policies — adapted contracts

**Cache.** `cache-lookup`, `cache-store`, and value-cache policies use a local
in-memory cache. GET eligibility, authorization/private-response rules,
duration, key, default value, and policy order follow the documented subset.
`prefer-external` falls back to local cache; `external` is unsupported. A
value stored is seen at once by later lookups in the same request, except a key
that request already looked up and missed: as on a live service (2026-12-11),
that key keeps missing until the request next waits on a backend, a callout or
a retry interval. A local cache is volatile and single-process, so shared
regional/distributed cache behaviour is not promised.

**Throttling and quotas — supported subset.** `rate-limit` and
`rate-limit-by-key` support subscription/key counters with the documented
status families and headers. `throttling.algorithm` selects `sliding-window`
(the default, for classic behaviour) or `token-bucket` (for v2 behaviour).
Token buckets start full, refill continuously at `calls / renewal-period`,
and cap their available tokens at `calls`. The guide's six-call, sixty-second
bucket admits one additional call after ten seconds. `quota-by-key` supports
call limits, bandwidth limits, or both, with response-conditioned increments
and renewal. Repeated policies sharing a key count each request once.
Bandwidth is counted in bytes, request and response with their headers, as a
live service counted them (see [throttling findings](policy-validation/throttling-findings.md));
exhaustion rejects the next request with 403 and Retry-After. Counters are local to one gateway process;
distributed counter drift and cross-gateway synchronization are not claimed.
Evidence: `tests/test_advanced_throttling_guide.py`,
`tests/test_policy_throttling.py`, the
[advanced throttling guide](https://learn.microsoft.com/en-us/azure/api-management/api-management-sample-flexible-throttling),
and [quota-by-key reference](https://learn.microsoft.com/en-us/azure/api-management/quota-by-key-policy).
Confidence: `verified-subset` for these local algorithms and limits.

**Backend pools.** Pool backends support local priority/weight selection,
failover, session affinity, and circuit breakers on a pool's members or a single
backend. Three things match a live service recorded on 2026-12-08
(`tests/test_live_apim_gateway.py`): an open circuit answers 503 with no body and
a `Retry-After` date; `context.LastError` gives the reason `CircuitBreakerIsOpen`,
or `PoolIsInactive` when no member of a pool can be used; and the affinity cookie
holds the chosen backend's ID in base64, for the API's path. The cookie is
`Secure`, so a client keeps it only over HTTPS: on `http://localhost` send it
yourself. Azure's distributed breaker timing and member selection are not claimed.

**AI policies.** `llm-token-limit` and `llm-emit-token-metric` are local adapted
policies. They parse supported OpenAI/Anthropic/Vertex usage shapes, count local
streaming responses, and emit OTEL counters. Semantic cache and content safety
are adapted too: the gateway runs the policies as a client of the sibling AI
Foundry simulator, which does the embedding and moderation
([AI-GATEWAY.md](AI-GATEWAY.md)). Tokenization and metric backend behaviour do
not claim Azure identity; the remaining-quota header and variable are never
set, as on a live service. Refusal wording, the
`Retry-After` wait, the `>`/`>=` edges, `context.LastError` and the counting of
streamed replies match a live service (`tests/test_live_apim_batch1.py`).

**Evidence.** [cache lookup](https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy),
[caching overview](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-cache),
[rate limit](https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy),
[advanced throttling](https://learn.microsoft.com/en-us/azure/api-management/api-management-sample-flexible-throttling),
[backends](https://learn.microsoft.com/en-us/azure/api-management/backends), and
[AI gateway policies](AI-GATEWAY.md). Confidence: `adapted`.

## Management and observability — local control-plane contract

**Contract.** Bearer-token-protected local CRUD, inspection, replay, traces, and
OTEL integration support development workflows. Resource IDs and JSON shapes
are APIM-shaped projections, not ARM or SDK wire compatibility.

**Inputs and defaults.** Management is available when `control_plane.enabled`
is true and a local client is configured; otherwise `/apim/management/*` returns
`404`. Every request needs `Authorization: Bearer <token>`: a missing or invalid
token returns `401` and an insufficient role returns `403`. A token comes from
`POST /apim/oauth2/v2.0/token` with `grant_type=client_credentials`, which stands
in for Entra ID and lasts `control_plane.token_lifetime_seconds` (an hour by
default). API discovery filters the API collection to the signed identity's API
grants. Identities with a service-wide reader role can read the full API
collection. Writes synchronously update local config and
reload the gateway. Trace lookup uses the local trace ID and optional trace
headers. Logger and diagnostic resources preserve descriptive settings.

**Order and result.** Management writes are validated and normally reflected in
subsequent gateway requests. Management updates prepare and validate the new
configuration, atomically replace a configured local file, then publish it in
memory. A persistence failure leaves the running configuration unchanged;
this does not provide distributed transactions, concurrent-writer coordination,
or durability for a temporary container filesystem. See
`tests/test_management_save_workflows.py` and [the local lifecycle](LOCAL-LIFECYCLE.md).
Replay executes through the same local
gateway pipeline. Trace summaries expose policy steps, routing, selected
backend, cache/throttle actions, and forwarded-header fields where enabled.

**Saves and deletes.** These match answers recorded from a live service on
2026-12-08, held in `tests/test_live_apim_saves.py`:

- A value Azure would refuse returns `400` with Azure's message: a malformed
  URL, name or email, a name or path already taken, a scope that does not exist,
  or a subscription state change Azure does not allow.
- A product `PUT` resets the fields it leaves out.
- Deleting a resource that others use returns `400` and names them. Deleting a
  product that has subscriptions needs `?deleteSubscriptions=true`.
- Deleting a resource that is not there returns `204`.
- A single resource is returned with an `ETag`. A write with an `If-Match` that
  no longer matches returns `412`. Without `If-Match` the write goes ahead.

**Errors and exclusions.** ARM authentication, asynchronous ARM operation
semantics, Azure RBAC, Application Insights ingestion, and
full diagnostic logger routing are unsupported. OTEL/Grafana and local traces
are the observability implementation; simulator-only response/correlation
headers are opt-in adaptations.

**Evidence.** [set/edit policies](https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies),
[APIM tracing](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-api-inspect),
`docs/APIM-SDK-SURFACE-GUIDE.md`, and the management/trace owner tests in
`contract_matrix.yml`. Confidence: `adapted`.

## API policy planning and conditional apply

**Contract.** Plan an API-level policy change against the running gateway. The
plan validates the proposed XML against the current configuration and returns a
unified diff and the current authored policy's ETag without saving the change.

**Inputs and result.** Send `{"xml": "..."}` to
`POST /apim/management/policies/api/{api_id}` with API read access. An authored
GET and a successful PUT on the same path return an `ETag` header. Apply the
reviewed XML with API write access and the plan's ETag in `If-Match`. If the tag
differs from the current one, the gateway returns HTTP 412 and keeps the stored
policy. `apply-policy` requires a specific ETag. Existing policy PUT requests
can omit the header.

**Scope.** The conditional check and write run together in one gateway process.
The tag identifies the API and its authored XML. Effective policy and its
inherited inputs can change independently. Use the
[CLI workflow](MANAGEMENT-API.md#review-and-apply-an-api-policy) to review and verify
the change.

**Evidence.** [Get an API policy](https://learn.microsoft.com/en-us/rest/api/apimanagement/api-policy/get?view=rest-apimanagement-2024-05-01),
[Update an API policy](https://learn.microsoft.com/en-us/rest/api/apimanagement/api-policy/create-or-update?view=rest-apimanagement-2024-05-01),
and [APIOps workflow](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/devops/automated-api-deployments-apiops).
See [policy change tests](../tests/test_api_policy_changes.py). Confidence: `adapted`.

## API artifact promotion

**Contract.** Extract an authored HTTP API as a versioned JSON artifact with an
OpenAPI document, API policy XML, and operation policy XML keyed by
`operationId`. The OpenAPI server URL is the API's relative gateway path.
Use the [local APIOps tutorial](APIOPS.md) to review the artifact in Git and
promote it to a second gateway.

**Inputs and result.** API readers can GET or POST to
`/apim/management/apis/{api_id}/artifacts`. POST validates the proposed
artifact against the target configuration and returns a diff and a target
ETag. PUT requires API write access and the exact `If-Match` value. The
server returns HTTP 428 for a missing precondition and HTTP 412 for a stale
one. The API definition and policies are published together. A plan can
target a new API when you supply its upstream base URL.

**Scope.** The ETag covers the target API's authored state on one gateway
process. Configure shared policies, named values, fragments, and other
dependencies in each target. API and operation settings outside the artifact
are target-local. The OpenAPI document uses the simulator's bounded REST
import and export support. Its `x-apim-simulator-query-mode` extension
preserves required query parameter routing. Extraction rejects GraphQL,
operation-specific authorization, query constraints outside the OpenAPI
subset, and operation orders that cannot be expressed as OpenAPI path groups.

**Evidence.** [Microsoft Learn APIOps guide](https://learn.microsoft.com/en-us/azure/api-management/how-to-manage-apiops-cli)
and [artifact promotion tests](../tests/test_api_artifacts.py). Confidence:
`adapted`.

## Product artifact promotion

**Contract.** A versioned product artifact carries product metadata and
policy XML, API-level membership, and an OpenAPI and policy artifact for each
member API. It carries the IDs of referenced named backends and the IDs,
display names, and secret flags of referenced named values.

**Inputs and result.** GET, POST, and PUT use
`/apim/management/products/{product_id}/artifacts`. GET and POST require
service-wide read access. PUT requires service-wide write access and the
exact plan ETag in `If-Match`. POST validates the staged product, APIs,
and override dependencies and returns a diff and the override IDs. A
successful PUT saves them together. A missing precondition returns HTTP 428.
A stale ETag returns HTTP 412. The tag covers the destination's authored
configuration on one gateway process.

**Scope.** Override files can supply direct API upstream URLs, named backend
URLs, and named values. Existing target subscriptions, groups, tags, and
unrelated product memberships are managed on the target. Supported bundles
use API-level membership and routing. Plans reject removal of a target
product's API links, policies with fragment includes, and dynamic backend
IDs. Use the [product promotion walkthrough](APIOPS.md#promote-a-product-and-its-apis).

**Evidence.** [Microsoft Learn APIOps guide](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/devops/automated-api-deployments-apiops)
and [product artifact tests](../tests/test_product_artifacts.py). Confidence:
`adapted`.

## Service artifact promotion

**Contract.** A versioned service artifact includes the authored gateway
policies, shared policy fragments, products, API-level product links, and
REST API artifacts. The dependency inventory includes references from all
promoted policy scopes and fragments. Stack overrides supply direct API
upstream URLs, named backend URLs, and named values.

**Inputs and result.** GET, POST, and PUT use
`/apim/management/service/artifacts`. GET and POST require service-wide read
access. PUT requires service-wide write access and the exact plan ETag in
`If-Match`. The plan validates the destination candidate and returns a diff
and override IDs. It reports drift for APIs, products, fragments, gateway
policy, API ordering, and authored stack overrides. Apply saves the
configuration in one update. A missing precondition returns HTTP 428. A stale
ETag returns HTTP 412.

**Reconciliation.** With a baseline, a plan identifies Git-only changes,
live-only changes, matching changes, and conflicts for APIs, products,
fragments, gateway policy, and API order.

**Reviewed plans.** The optional `reviewed` request flag binds a plan ETag
to the destination configuration, artifact, baseline if supplied, and
overrides. Use the same flag and inputs to apply. The CLI can read artifacts
directly from Git and reports the resolved commit IDs.

**Prune.** Supply the previously deployed Git artifact as a baseline. The
plan reports APIs, products, fragments, and API-to-product links that exist
on the destination and in the baseline but are absent from the desired
artifact. Both plan and apply take an explicit prune option. The prune plan's
ETag binds the destination state and the reviewed artifact, baseline, and
overrides to one gateway process. Active references and governance locks can
block deletion. Unlinks cannot open a previously protected API.

**Scope.** Destination-only APIs, products, and fragments are retained. The
artifact replaces gateway policies and updates listed resources. It supports
API-level product membership and the [API artifact subset](#api-artifact-promotion).
Legacy route-only configurations require separate management.
Subscriptions, credentials, portal content, and service
infrastructure are destination-local.

**Evidence.** [Service promotion walkthrough](APIOPS.md#promote-a-service),
[service artifact tests](../tests/test_service_artifacts.py),
[service prune tests](../tests/test_service_prune.py), and
[Microsoft Learn APIOps guide](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/devops/automated-api-deployments-apiops).
Confidence: `adapted`.

## Local tutorial services

API-scoped debug credentials authorize tracing for at most one hour using
`Apim-Debug-Authorization`; trace lookup uses `Apim-Trace-Id`. Local monitoring
provides metrics, management activity logs, sampled gateway resource logs, and
Fired/Resolved alert events with local action groups. Observations and credentials
are in-memory; settings and rules persist. These additions do not consume request
bodies or change policy results.

The developer portal maintains independent draft/published branding, theme, pages
and uploaded images. Protected preview sees drafts; anonymous consumers see only
published content. The portal groups API versions and generates Segment, Header,
or Query selectors. Product publication controls discovery; terms and limits apply
to consumer signup. Management-created products default to unpublished.

The operator console authors product publication and API membership, response
examples and operation-level mock policies, and cloned API versions. The local
response-example and mock-response editing endpoints update only their selected
fields from staged configuration, preserving other metadata and policies.
New JSON examples retain scalar string types through mocking and OpenAPI export;
legacy raw JSON text examples retain their existing interpretation. These
editing endpoints are local conveniences for the
[mock response tutorial](https://learn.microsoft.com/en-us/azure/api-management/mock-api-responses).
Conditional mock policies and a direct earlier `return-response` require XML
editing in Design. Inherited policy behaviour is checked through Test and effective
policy inspection.

API Center maintains a persisted one-way local catalog of all source APIs,
including optional exported OpenAPI. Create/edit/delete operations synchronize
immediately; unlink removes synchronized assets. One link is allowed per simulator.

Evidence: [local tutorial guides](tutorials/apim-get-started/README.md),
`tests/test_debug_credentials.py`, `tests/test_local_monitoring.py`,
`tests/test_portal_customization.py`, `tests/test_local_api_center.py`,
`tests/test_product_authoring.py`, `tests/test_operation_authoring.py`, and
`tests/test_version_workflow.py`. The browser journey runs through
`make smoke-authoring` against an existing local stack.

## Expression context and header values

**Contract.** `context.Subscription`, `Product`, `User`, `Api`, `Operation` and
`Deployment` have the members a live gateway compiled on 2026-12-17, with the values it
gave. `tests/test_live_context_members.py` replays them for a key with and without an
owner, an API's key, an all-APIs key and no key. A member the gateway refused is refused
when the policy is saved.

- `context.Product.Apis` is always empty.
- `context.GraphQL` fails outside a resolver, even when it is only compared with `null`.

**Header values.** `set-header` refuses a value with a control character or a line break:
the call gets the generic 500, with the reason `ExpressionValueValidationFailure`. The
gateway checks only the low byte of each character, so `Ā`, `–`, `“`, `✓` and most emoji
are refused too. A value of whitespace alone is not checked. Encode such text, for example
with `System.Net.WebUtility.UrlEncode`, before you put it in a header.

A value that passes is sent one byte a character, by .NET Framework's Latin-1 best fit:
`Ł` is sent as `L`, `•` as `.`, and a character with no fit, such as `€`, `あ` or `Ĳ`, as
`?`. A value of whitespace alone is sent untrimmed, and left out of a reply to the caller.

A policy that reads back a header it set gets the value whole. A header the caller sent is
split at each comma, quoted or not, and each part is trimmed; a value with no comma is
left as it came. `tests/test_live_header_values.py` replays all 544 recorded cases.

## Evidence maintenance rule

When adding a supported contract, add one focused owner test and one Microsoft
Learn link. When behaviour is intentionally adapted, record the adaptation in
the contract and matrix before changing the implementation. When a reference
is silent, label the local choice as an inference instead of presenting it as
Azure behaviour.

## Policy guide adapters — local contracts

The thirteen policy guide journeys live in `examples/apim-policies`. Their
[dated inventory](policy-validation/INVENTORY.md) records source hashes,
fixtures and explicit adaptations. Validation proves the listed outcomes,
not every policy reference or every supported .NET expression.

**Messaging and logging.** A separate Compose HTTP pub/sub container implements
queue FIFO, independent topic subscriptions, TTL and sender permissions.
`send-service-bus-message` maps namespace/identity to an explicit local binding;
`log-to-eventhub` maps logger destinations to broker topics. Logging's local
`ToHttpMessage` helper preserves bodies and filters credentials. It replaces
C# LINQ serialization used by the source guide. `send-one-way-request` schedules
a background HTTP notification without changing the original response on a
transport failure. AMQP, Azure delivery infrastructure and Moesif analytics
are outside this adapter's contract.

**Secrets.** Named value display-name changes update references. An explicitly
configured local vault base maps secret identifiers to a read-only HTTP secret
endpoint, with no external fallback. Secrets are refreshed for subsequent
requests. Environment overrides remain available. This simulates the guide's
secret rotation workflow without cloud identity or Key Vault dependencies.

**GraphQL.** Schema-driven execution supports HTTP data-source field resolvers,
arguments, nested parent values and resolver request/response policies. Local
management APIs author schemas and resolver mappings. This guide's HTTP resolver
workflow does not establish Cosmos DB or Azure SQL resolver support.

Management saves follow the service: a resolver needs a description, each field has at
most one resolver, and a resolver's policy takes the elements and the order the service
takes. A configuration file may leave the description out.

What a caller gets back follows a live gateway, recorded on 2026-12-17. The replies, to
the byte, and the requests each resolver sent are replayed by `tests/test_live_graphql.py`
and `tests/test_live_graphql_resolvers.py`:

- An invalid query, or a field whose resolver fails, is a 200 with `errors`. The
  message names the field and never the backend; the cause is in the gateway's log.
- Parsing, validation, variables and introspection have the gateway's rules and wording,
  which are those of GraphQL.NET.
- An empty body, a body that is not a JSON object, or a content type other than
  `application/json` or `application/graphql`, with nothing after it, runs on-error and
  returns an empty 200.
- Within one call, equal requests to a backend are sent once if they succeed. Give a
  request something of its own, such as a header with a new GUID, to send each one.
- In a resolver's policies `context.Api`, `context.Operation` and `context.Deployment` are
  null, and a missing `context.GraphQL.Arguments` value is a JSON null rather than `null`.

The gateway differs from the documentation in these, and the simulator does the same
unless the table says otherwise:

| The documentation says | A live gateway did (2026-12-17) |
| --- | --- |
| `operationName` [picks the operation](https://spec.graphql.org/October2021/#GetOperation()) to run | Ran the first one. A resolver reads `Query` or `Mutation` as the `operationName`, whatever was sent |
| A variable must [match the type](https://spec.graphql.org/October2021/#sec-All-Variable-Usages-are-Allowed) of the argument it is used for | Took any list for any list, and any non-null type for any non-null type: `Int!` passes for `String!` |
| Introspection lists [`specifiedByURL`](https://spec.graphql.org/October2021/#sec-Schema-Introspection) and repeatable directives | Has neither field, and lists only `include`, `skip` and `deprecated` |
| A schema with [type errors](https://spec.graphql.org/October2021/#sec-Type-System) is not valid | Saved it. Calls then failed with an error, or with an empty 200 |
| (Not mentioned) a new schema that cannot be parsed | Answered 200 and kept the schema it had |
| (Not mentioned) an `http-response` with an unknown policy fragment | Saved it, and the field failed at each call. The simulator refuses the save |
| (Not mentioned) an unknown name in a resolver's expression | Refused the save. The simulator saves it, and the field fails at each call |
| (Not mentioned) `//` inside an expression written with `&quot;`, saved as `rawxml` | Refused the save, taking the rest of the line for a comment. The simulator accepts it |

**Authoring and debugging.** Copilot and VS Code guides are represented by
local management authoring, execution of the documented prompt outcomes,
trace variables/steps and replay. No Azure CLI emulation or editor extension
is involved.
