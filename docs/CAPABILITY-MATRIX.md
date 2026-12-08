# APIM Simulator Capability Matrix

This document maps simulator features to Azure APIM concepts and their Terraform resource equivalents.

The management surface below is available when `control_plane.enabled` is `true` with at least one local client.
Requests need `Authorization: Bearer <token>`.
For the narrower fidelity promise, see [FIDELITY-CONTRACTS.md](FIDELITY-CONTRACTS.md)
and [contracts/contract_matrix.yml](../contracts/contract_matrix.yml). The
matrix below is a capability inventory, not a claim of full APIM parity.

## Legend

| Status | Meaning |
|--------|---------|
| Yes | Implemented subset; read the note and fidelity contract for its boundary |
| Partial | Implemented subset with adaptations or missing options |
| No | Not implemented or explicitly out of scope |
| N/A | Not applicable to simulator |

New contract entries use `supported`, `adapted`, and `unsupported`. Historical
rows retain the older labels so the matrix remains easy to scan.

## Gateway / Service Level

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Health endpoint | Yes | N/A | `/apim/health` |
| Startup probe | Yes | N/A | `/apim/startup` |
| Gateway error envelope | Yes | N/A | Public API routes return `{"statusCode": <int>, "message": "<text>"}` with `application/json`; `/apim/management`, `/apim/portal`, and health/probe routes retain their local FastAPI response shapes |
| Config reload | Yes | N/A | `/apim/reload` + file watcher |
| Reset to baseline | Yes | N/A | `POST /apim/management/reset` restores the configuration the process started with and empties traces, logs, caches, rate-limit and quota counters, circuit-breaker state and fault rules. Simulator-only. See [reset without a restart](LOCAL-LIFECYCLE.md#reset-without-a-restart) |
| CORS | Yes | `azurerm_api_management` | Gateway API CORS comes only from the `cors` policy; `allowed_origins` in config now only covers the simulator's own `/apim/*` endpoints |
| Public network access | Partial | `azurerm_api_management.public_network_access_enabled` / AzAPI `properties.publicNetworkAccess` | Imported into service metadata only; local reachability is not enforced |
| Client cert (mTLS) | Yes | `azurerm_api_management.client_certificate_enabled` | `client_certificate.mode` |
| Negotiate client cert | Yes | `azurerm_api_management.hostname_configuration.negotiate_client_certificate` | Via proxy headers |
| SKU selection | N/A | `azurerm_api_management.sku_name` | Simulator is single-instance |
| Zones / HA | N/A | `azurerm_api_management.zones` | Not applicable |
| Multi-region gateways | Adapted | `azurerm_api_management.additional_location` | Run one simulator per region with the same config and `APIM_REGION`, which policies read as `context.Deployment.Region`. The [regional gateways example](../examples/regional-gateways/README.md) puts an nginx global URL in front with priority failover in place of Traffic Manager performance routing; there is no latency-based selection or configuration replication between instances |
| Virtual network type | Partial | `azurerm_api_management.virtual_network_type` / AzAPI `properties.virtualNetworkType` | Imported into service metadata only; use docker/k8s networking for actual topology |
| Gateway error responses | Yes | N/A | Errors raised by the gateway itself use APIM's `{"statusCode","message"}` body. Missing and invalid subscription keys, keys for inactive subscriptions, and keys that don't cover the API all return 401 with APIM's messages and a `WWW-Authenticate: AzureApiManagementKey` challenge. An unreachable backend returns `500 Internal server error` |
| Backend request headers | Yes | N/A | The backend gets its own `Host` and an `X-Forwarded-For` with the client address appended. The subscription key is forwarded, as in APIM. Simulator identity headers (`x-apim-user-*`, `x-ms-client-principal*`, `x-user-*`, `x-apim-products`) are sent only with `inject_simulator_identity_headers: true` |
| Simulator response headers | Adapted | N/A | `x-apim-simulator` and `x-correlation-id` are sent only with `emit_simulator_response_headers` / `propagate_simulator_correlation_id`; APIM sends neither |
| Custom domains / hostnames | Partial | `azurerm_api_management.hostname_configuration` / AzAPI `properties.hostnameConfigurations` | Imported as service hostname metadata; TLS termination remains external |
| Self-hosted gateway | Adapted | `azurerm_api_management_gateway` | Configuration-pull mode assigns APIs to `managed` or named gateways, authenticates `/apim/management/gateways/{id}/configuration` with a per-gateway token, uses ETags and last-known-good state, and executes the data path locally. The token lifecycle, heartbeat, encrypted distribution and HA behaviour are simulator adaptations. See [self-hosted gateway mode](SELF-HOSTED-GATEWAY.md) and the separate [management gateway mode](MANAGEMENT-GATEWAY.md) |

## Runtime Scenarios

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Direct public compose path | Yes | N/A | [`compose.yml`](../compose.yml) + [`compose.public.yml`](../compose.public.yml) on `http://localhost:8000` |
| Edge HTTP compose path | Yes | N/A | [`compose.yml`](../compose.yml) + [`compose.edge.yml`](../compose.edge.yml) on `edge.apim.127.0.0.1.sslip.io:8088` |
| Edge TLS compose path | Yes | N/A | [`compose.yml`](../compose.yml) + [`compose.edge.yml`](../compose.edge.yml) + [`compose.tls.yml`](../compose.tls.yml) on `edge.apim.127.0.0.1.sslip.io:9443` |
| Private internal compose path | Yes | N/A | [`compose.yml`](../compose.yml) + [`compose.private.yml`](../compose.private.yml); smoke uses internal probe container |
| Management gateway compose path | Yes | N/A | [`compose.yml`](../compose.yml) + [`compose.public.yml`](../compose.public.yml) + [`compose.management-gateway.yml`](../compose.management-gateway.yml): management gateway on `http://localhost:8000`, serving gateway on `http://localhost:8001` |

## APIs and Operations

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| API definition | Yes | `azurerm_api_management_api` | `apis` map in config |
| API revision metadata | Partial | `azurerm_api_management_api.revision` / `revision_description` | Metadata is imported and exposed through local management CRUD; multiple APIM revisions collapse into one active local API for runtime behaviour. Management-created snapshots support revision URLs, policies, offline state and promotion. Imported metadata does not reconstruct complete snapshots. See [fidelity contract](FIDELITY-CONTRACTS.md#revisions-and-releases--local-snapshot-contract) |
| API releases | Partial | `azurerm_api_management_api_release` | Imported and exposed through CRUD at `/apim/management/apis/{api_id}/releases`; local releases promote snapshots and record change-log notes |
| Global schemas | Yes | `azurerm_api_management_global_schema` | `global_schemas` map; imported, and exposed through CRUD at `/apim/management/schemas`. `validate-content` resolves an explicit `schema-id` here before API schemas, as Azure does |
| Operations | Yes | `azurerm_api_management_api_operation` | `operations` within API |
| API schemas | Partial | `azurerm_api_management_api_schema` | Imported and exposed read-only via `/apim/management/apis/{api_id}/schemas`; write endpoints are not implemented |
| Operation descriptions and template params | Yes | `azurerm_api_management_api_operation` | Imported from operation metadata blocks and projected through management APIs |
| Operation request metadata | Partial | `azurerm_api_management_api_operation.request` | Imported and projected through management APIs, and can be authored on operation PUT; request validation is not enforced at runtime |
| Operation response metadata | Partial | `azurerm_api_management_api_operation.response` | Imported and projected through management APIs, and can be authored on operation PUT; runtime uses them for `mock-response` examples but not full schema enforcement |
| Path routing | Yes | - | Operations match their full URL template segment by segment: `{param}` takes one segment, `{*param}` and `/*` take the rest, query-string template parts must match, literal segments beat parameters, and the API URL suffix matches case-insensitively. An unmatched request is `404 {"statusCode":404,"message":"Resource not found"}`. An API with no operations serves nothing, as in APIM. Tie-breaking between equally specific templates is not documented by Microsoft; declaration order decides. Routes declared directly under `routes` (outside `apis`) keep simulator prefix matching |
| Method routing | Yes | - | Per-operation `method` |
| Template parameters | Yes | - | Matched values are exposed as `context.Request.MatchedParameters` |
| API Version Sets | Yes | `azurerm_api_management_api_version_set` | Header/Query/Segment schemes; a version identifier is required, except an API with `api_version: null` models APIM's unversioned Original API. No simulator-only default-version fallback. Segment-version requests expose the public versioned path through `context.Request.Url.Path` while the upstream route remains normalized |
| API protocols | Yes | `azurerm_api_management_api.protocols` | `ApiConfig.protocols` accepts `http`/`https`; the request scheme uses the first `X-Forwarded-Proto` value when present, and a disallowed scheme returns the existing 404 Resource not found envelope because Learn documents the property but not the rejection response |
| OpenAPI import | Partial | `azurerm_api_management_api` (import block) | Bounded projection implements the documented OpenAPI 2/3.0.x projection, first HTTPS server selection, required-query translation, operation ID normalization, and GET/HEAD/OPTIONS body omission. Unsupported constructs are rejected; see [fidelity contract](FIDELITY-CONTRACTS.md#openapi-import--verified-subset) |
| GraphQL | No | `azurerm_api_management_api` | Not implemented |
| WebSocket | No | `azurerm_api_management_api` | Not implemented |
| MCP pass-through APIs | Adapted | `azapi_resource` (`Microsoft.ApiManagement/service/apis`, `type: mcp`) | Imported as a streaming HTTP API with POST, GET and DELETE on each MCP endpoint `uriTemplate`, routed to `backendId` or `serviceUrl`; API policies attached with `azurerm_api_management_api_policy` apply. Per-tool access is a policy pattern, as in Azure: see [examples/mcp](../examples/mcp/README.md). APIM's REST-to-MCP tool generation is not emulated |

## Products and Subscriptions

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Products | Yes | `azurerm_api_management_product` | `products` map |
| Product-API association | Yes | `azurerm_api_management_product_api` | `products` list on route/API |
| Product-group association | Yes | `azurerm_api_management_product_group` | Descriptive link resources under `/apim/management/products/{product_id}/groups` |
| Product publish state | Yes | `azurerm_api_management_product.published` | `state`: `published`, `not_published`; publication filters the consumer portal, while a valid product subscription continues to authorize gateway access. API-, all-APIs-, and service-scoped subscriptions do not select product context. Config-authored products default to `published`. See [subscriptions](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions) |
| Subscriptions | Yes | `azurerm_api_management_subscription` | `subscription.subscriptions`; product scope remains the `products` list, API scope uses `api_id`, all-APIs scope uses `all_apis`, and the service-scoped all-access form uses explicit `service_scoped: true` (never enabled by default). Terraform import maps `api_id` and `product_id`; when neither is present it imports all-APIs scope. Unknown or conflicting scope fields are rejected. |
| Primary/secondary keys | Yes | - | `keys.primary`, `keys.secondary` |
| Subscription state | Yes | `azurerm_api_management_subscription.state` | `active`, `suspended`, `cancelled`, `submitted`, `rejected`, `expired`; only `active` keys authenticate, and inactive keys return APIM's 401 invalid-key envelope |
| Subscription key names and forwarding | Yes | `azurerm_api_management_api.subscription_key_parameter_names` | Defaults are `Ocp-Apim-Subscription-Key` and `subscription-key`; keys are forwarded to backends by default and can be removed by inbound policy |
| Bearer subscription key | Yes | - (`azapi_resource` body only) | `"subscription_key_bearer": "enabled"` on an API accepts the key as `Authorization: Bearer <key>`, as Azure's `subscriptionKeyParameterNames.bearer` does. Off by default. Checked after the header and the query parameter; a wrong key there is not retried with the bearer value. Adapted: the `Authorization` header is forwarded to the backend, and a wrong bearer value gets the header-style `WWW-Authenticate` challenge; Azure documents neither. See [subscriptions](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions) |
| Subscription scope policy context | Yes | `azurerm_api_management_subscription.api_id` / `product_id` | API-, all-APIs-, and service-scoped keys authorize without a product and do not apply product-scope policies; `context.Subscription` still identifies the accepted subscription. |
| Key rotation | Yes | - | `/apim/management/subscriptions/{id}/rotate` |
| Require subscription | Yes | `azurerm_api_management_product.subscription_required`, `azurerm_api_management_api.subscription_required`, AzAPI `properties.subscriptionRequired` | Per-product and per-API toggles. An API that requires a subscription needs a key valid for it (API-, product-, all-APIs- or service-scoped), even with no product. An API that doesn't serves calls with any key or none, whatever its products or the gateway-wide setting require; a key for one of its products still applies that product's context. Configs that don't set the API flag (`apis.<id>.subscription_required`) keep the gateway-wide `subscription.required` behaviour. When an API is in an open product, a key that can't be accepted is ignored and no key is needed; the request is served in the open product's context (a valid key still supplies the subscription context). The key header wins over the query parameter even when empty; an empty value counts as a missing key. See [subscriptions](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions) |
| Subscription bypass | Yes | - | Header conditions |
| Approval required | Yes | `azurerm_api_management_product.approval_required` | `approval_required` on products; pending subscriptions stay `submitted` until approved |
| Subscription limits | Partial | `azurerm_api_management_product.subscriptions_limit` | Positive limits are enforced at portal sign-up with HTTP 409 when reached; omit the limit for unrestricted sign-up |
| Local email notifications | Adapted | `azurerm_api_management.notification` / email templates | Approval, activation, and rejection flows render Azure-shaped messages into an in-memory outbox that needs a management bearer token; see [email notifications](EMAIL-NOTIFICATIONS.md) |

## Tags

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Tags | Yes | `azurerm_api_management_tag` | Global tag registry plus `/apim/management/tags` |
| API tags | Yes | `azurerm_api_management_api_tag` | Descriptive link resources under `/apim/management/apis/{api_id}/tags` |
| Product tags | Yes | `azurerm_api_management_product_tag` | Descriptive link resources under `/apim/management/products/{product_id}/tags` |
| Operation tags | Partial | `azurerm_api_management_api_operation_tag` | Imported and exposed through operation tag links; operation tag creation is adapted into the simulator's global tag registry |
| Tag descriptions | No | `azurerm_api_management_api_tag_description` | Not implemented |

## Users and Groups

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Users | Partial | `azurerm_api_management_user` | Local CRUD + Terraform import; descriptive only, no auth or password enforcement |
| Groups | Partial | `azurerm_api_management_group` | Local CRUD + Terraform import; still descriptive only |
| Group membership | Partial | `azurerm_api_management_group_user` | Terraform import plus descriptive link CRUD under `/apim/management/groups/{group_id}/users` |
| Built-in groups | No | - | Administrators/Developers/Guests |

## Authentication / Authorization

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| OIDC/JWT validation | Yes | `azurerm_api_management.sign_in` / policies | Multi-issuer support |
| JWKS fetching | Yes | - | Via `jwks_uri` |
| Static JWKS | Yes | - | Inline `jwks` in config |
| Audience validation | Yes | - | Per OIDC provider |
| Issuer validation | Yes | - | Auto-selects by token `iss` |
| Scope enforcement | Yes | - | `authz.required_scopes` |
| Role enforcement | Yes | - | `authz.required_roles` |
| Claim enforcement | Yes | - | `authz.required_claims` |
| OAuth2 authorization server | No | `azurerm_api_management_authorization_server` | Use external IdP |
| OpenID Connect provider | Partial | `azurerm_api_management_openid_connect_provider` | Via `oidc_providers` |
| Identity provider | No | `azurerm_api_management_identity_provider_*` | Use external IdP |

## Policies

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Inbound policies | Yes | `azurerm_api_management_api_policy` | XML format |
| Policy expressions | Partial | - | C#-style single statements and a focused multi-statement subset (`var`/explicit local declarations, assignment, `if`/`else`, `return`), ternaries (also nested in arguments), `??` null coalescing, numeric casts, `Convert.ToInt32`/`ToInt64`/`ToDouble`/`ToBoolean`/`ToString`, `Math.Max`/`Min`/`Abs`/`Ceiling`/`Floor`, `Equals` with `StringComparison`, `DateTime.ToString` with custom `yyyy`/`MM`/`dd`/`HH`/`mm`/`ss`/`fff` specifiers, supported request/response/variable context members, selected string/dictionary members, interpolation, and `JObject` body conversion. `Regex.IsMatch` (with an optional `RegexOptions` value), `Regex.Match`/`Replace`, `Uri.EscapeDataString`/`UnescapeDataString`, `Int32`/`Int64.TryParse` with `out` locals, `Substring`, single-parameter lambdas with `Any`/`All` (for example `context.Request.Url.Query.Keys.Any(k => k != "cursor")`), and `context.Request.OriginalUrl` (`Scheme`, `Host`, `Port`, `Path`, `QueryString`, `Query`, as the caller sent it) are available; the `System.`-qualified spellings of these types are accepted too. `JObject` indexers return null for an absent property, and `.Value<T>()` on that null returns null (C# would throw unless it is written `?.Value<T>()`); `context.Subscription` is null for a call without a subscription; `context.Variables.GetValueOrDefault(name)` without a default returns null. Null-conditional `?.` returns null for a null receiver, for example `context.Product?.Name` on a call without a product; only that member is null-safe (`a?.b.c` still fails on `.c` when `a` is null), and method arguments are evaluated even when the receiver is null. `?[` is read as a plain indexer. Request/response headers and query collections retain repeated values as arrays; `GetValueOrDefault` returns comma-separated values. `context.Request.Body` and `context.Response.Body` implement `As<string>`/`As<JObject>` with the documented consuming default and `preserveContent` option. Unsupported C# 7 syntax and .NET members remain unimplemented. A live gateway reports a body that is not JSON as `The message body is not a valid JSON.` followed by where its parser stopped; the simulator reports that first sentence. See [policy expressions](https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions), [conditional operator](https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/operators/conditional-operator), and [arithmetic operators](https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/operators/arithmetic-operators). |
| Outbound policies | Yes | - | `<outbound>` section |
| On-error policies | Partial | - | Inbound, backend, and outbound policy errors, expression failures, backend connection failures and `fail-on-error-status-code` jump to `on-error` with `context.LastError` (`Source`, `Reason`, `Message`, `Scope`, `Section`, nested `Path`, and optional `PolicyId`) and the error status in `context.Response.StatusCode`. Refusals from `rate-limit`, `quota`, `ip-filter`, `check-header`, `validate-jwt`, and the validation policies count as errors. For outbound validation prevent errors, `Reason` names what was undefined (`StatusCodeNotDefined`, `ContentTypeNotDefined`, `ResponseHeaderNotDefined`), `Message` keeps the validation details, and the client receives APIM's generic 502 response in its JSON envelope. Without a `return-response`, the caller gets the error's own response plus headers set in `on-error`; deliberate `return-response` and `mock-response` short-circuits do not enter `on-error`. The parser admits only policies listed by the [error handling policy](https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies) reference. Microsoft documents the jump into `on-error` but is silent about a new error raised while executing `on-error`; the simulator preserves its existing propagation behaviour. |
| Policy inheritance | Yes | - | Per-section global -> (workspace) -> product -> API -> operation; each child `<base />` is replaced in place by the parent section, while omitting it suppresses that parent section. A section that is present without `<base />` (including an empty one such as `<backend />`) drops the parent section. A section omitted from the document inherits the parent as if it held `<base />`: Learn says `base` is included by default in each section but does not state the omitted case, so this is inferred. A scope with no document is skipped. Workspace APIs run the workspace scope after global ([WORKSPACES.md](WORKSPACES.md)); product selection is adapted (see ADR 0003). Based on [policy scopes](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-policies) and [`base`](https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies). |
| `set-header` | Yes | - | Name and exists-action may be expressions; only `override`, `skip`, `append`, and `delete` are accepted. Multiple values are retained, CSV-joined for ordinary headers, and sent as separate lines for APIM’s documented exception headers. APIM-protected hop-by-hop headers and the client IP portion of `X-Forwarded-For` cannot be changed/deleted. |
| `rewrite-uri` | Yes | - | Rewrites the backend-relative path and query from `template`; `{name}` placeholders use operation path/query template parameters exposed as `context.Request.MatchedParameters`. Query parameters bound by the operation template are excluded from copied input parameters; other input query parameters are copied by default and are dropped with `copy-unmatched-params="false"`. `template` is required, may be a whole-attribute policy expression, and `copy-unmatched-params` may be a Boolean policy expression. The reference does not define the exact error text for an unmatched rewrite placeholder or invalid policy configuration, so those simulator messages are local. See [rewrite-uri](https://learn.microsoft.com/en-us/azure/api-management/rewrite-uri-policy) and [policy expressions](https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions). |
| `set-variable` | Yes | - | Writes to request-scoped `variables`; the required `value` attribute is enforced |
| `set-query-parameter` | Yes | - | Name and exists-action may be expressions; only `override`, `skip`, `append`, and `delete` are accepted. Multiple values remain repeated when forwarded upstream. Mutates outbound upstream query only |
| `set-body` | Partial | - | Literal text is preserved verbatim; request/response data uses APIM policy expressions. The request body is changed in inbound/backend and the response body in outbound. Explicit template values (including `liquid`), `xsi-nil`, and `parse-date` are rejected as unsupported rather than silently ignored ([set-body](https://learn.microsoft.com/en-us/azure/api-management/set-body-policy)) |
| `include-fragment` | Yes | - | Config-backed via `policy_fragments`, or loaded from `<id>.xml` or APIOps `<id>/policy.xml` files with `policy_fragments_directory` (see [core reusable fragments](../examples/policy-fragments/README.md)); `fragment-id` is required, aliases are rejected, and fragments cannot contain policy sections, `base`, or another include ([policy fragments](https://learn.microsoft.com/en-us/azure/api-management/policy-fragments), [include-fragment](https://learn.microsoft.com/en-us/azure/api-management/include-fragment-policy)) |
| `return-response` | Yes | - | All children are optional (default `200` with an empty body); supports document-order `set-status`, `set-header`, and `set-body`, and can start from a `response-variable-name` response object. `set-status` reason is carried in the local `ResponseSpec`; ASGI has no reason-phrase field, so the live HTTP response uses the server's standard phrase. The legacy simulator-only `<body>` child remains accepted. ([return-response](https://learn.microsoft.com/en-us/azure/api-management/return-response-policy), [set-status](https://learn.microsoft.com/en-us/azure/api-management/set-status-policy)) |
| `xml-to-json` | Adapted | - | `kind`, `apply` (`always`/`content-type-xml`), `consider-accept-header` and `always-array-child-elements`, in inbound, outbound and on-error. Microsoft does not document the mapping; it follows Json.NET (`@attribute`, `#text`, repeated elements as arrays, all values as strings), and `javascript-friendly` produces the same form as `direct`. See [XML and JSON transforms](XML-JSON-TRANSFORMS.md) |
| `json-to-xml` | Adapted | - | `apply` (`always`/`content-type-json`), `consider-accept-header`, `namespace-separator`, `namespace-prefix` and `attribute-block-name`; `parse-date` is accepted and dates are copied. See [XML and JSON transforms](XML-JSON-TRANSFORMS.md) |
| `retry` | Adapted | - | Runs child policies once, then again while `condition` holds, up to `count` (1-50) retries, with fixed, linear or exponential waits and `first-fast-retry`; all attributes accept expressions. Around `forward-request` the pipeline re-runs the children, re-selects the backend and forwards again; the condition sees the last response's status and headers but not its body, a transport failure ends retrying, and `return-response` in such a retry is rejected. See [retry policy](RETRY-POLICY.md) |
| `choose`/`when`/`otherwise` | Yes | - | Requires at least one `when` and a `condition` on each; a condition is an APIM `@(...)`/`@{...}` policy expression or a Boolean constant. The former simulator-only `header(...)`, `query(...)`, `method == ...` and `path.startswith(...)` shortcuts are rejected ([choose](https://learn.microsoft.com/en-us/azure/api-management/choose-policy)) |
| `check-header` | Yes | - | Requires the header; with `<value>` children, any one match passes (`ignore-case` selects case-insensitive compare); no children means presence only. `name`, `failed-check-httpcode`, `failed-check-error-message` and `ignore-case` are all required and may be expressions; the non-APIM `value` attribute is rejected. Failure: the configured status with `{"statusCode":N,"message":"<failed-check-error-message>"}` as `application/json`. The docs are silent on the body envelope (it follows the other policies) and on how a repeated header is compared (compared as the gateway received it). See [check-header](https://learn.microsoft.com/en-us/azure/api-management/check-header-policy) |
| `ip-filter` | Yes | - | `action` (required, `allow`\|`forbid`, may be an expression) with `<address>` (single IPv4/IPv6 address) and inclusive IPv4/IPv6 `<address-range from to>`; at least one is required, and the non-APIM `<cidr>` element and CIDR text in `<address>` are rejected. Fails closed with `403` when the caller address is missing or unparseable (`Failed to establish IP address for the caller. Access denied.`); otherwise `Caller IP address {ip} is not allowed. Access denied.` (allow, no match) or `Caller IP address is blocked. Access denied.` (forbid, match), as `{"statusCode":403,"message":...}` JSON. Status and body are not stated in the ip-filter docs; messages come from the [predefined policy errors](https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies). See [ip-filter](https://learn.microsoft.com/en-us/azure/api-management/ip-filter-policy) |
| `cors` | Yes | - | Origins (incl. `*`), methods, headers, expose-headers, `allow-credentials`, `preflight-result-max-age`, `terminate-unmatched-request` (default `true`; the docs contradict themselves), preflight answered from the policy before auth/backend, bypassed when an operation defines `OPTIONS`; `allowed-headers` not enforced as required; requested method/headers not checked on preflight (docs silent); product-scope `cors` is not consulted on preflight (APIM consults it when the key is in the query string) |
| `rate-limit` | Yes | - | Sliding window per subscription and per policy scope; skipped without a subscription key. Over the limit: `429` with `{"statusCode":429,"message":"Rate limit is exceeded. Try again in N seconds."}` and `Retry-After`. Supports `retry-after-header-name`, `retry-after-variable-name`, `remaining-calls-header-name`, `remaining-calls-variable-name`, `total-calls-header-name`, and nested `<api>`/`<operation>` limits. `renewal-period` is capped at 300 s. Implements the classic tiers' sliding window, not the v2 token bucket. See [rate-limit](https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy) |
| `rate-limit-by-key` | Yes | - | One sliding-window counter per `counter-key` across all scopes. Expression-valued `increment-condition`/`increment-count` are evaluated after the response, so the 429 lands one call later, as documented. Same 429 body and header attributes as `rate-limit`. See [rate-limit-by-key](https://learn.microsoft.com/en-us/azure/api-management/rate-limit-by-key-policy) |
| `quota` | Yes | - | `calls` and/or `bandwidth` (KB of request plus response body) per subscription and per policy scope; skipped without a subscription key. `renewal-period="0"` never renews. Over quota: `403` with `{"statusCode":403,"message":"Out of call volume quota. Quota will be replenished in hh:mm:ss."}` (or `Out of bandwidth quota`) and `Retry-After`. Adapted: APIM anchors periods to the subscription's start date, which the local model doesn't store, so periods start at the first counted call. See [quota](https://learn.microsoft.com/en-us/azure/api-management/quota-policy) |
| `quota-by-key` | Partial | - | Call quotas per `counter-key`, anchored at `first-period-start`, minimum period 300 s, incremented once per request even when several policies share a key. Same 403 body as `quota`. `bandwidth` is rejected as unsupported. See [quota-by-key](https://learn.microsoft.com/en-us/azure/api-management/quota-by-key-policy) |
| `validate-azure-ad-token` | Partial | - | Validates a bearer token from `Authorization` (or the named header, query parameter or `token-value`) against the tenant's keys discovered at `{entra_authority}/{tenant-id}/v2.0`. With the default Entra authority the tenant's v1 and v2 issuers are accepted; set `entra_authority` to a local OIDC provider to validate locally issued tokens, and then only its discovered issuer is accepted. Supports `audiences`, `backend-application-ids` (bare and `api://` audiences), `client-application-ids` (matched against `azp` or v1 `appid`), `required-claims`, failure status and message, and `output-token-variable-name`. `decryption-keys` are rejected. See [validate-azure-ad-token](https://learn.microsoft.com/en-us/azure/api-management/validate-azure-ad-token-policy) |
| `validate-jwt` | Partial | - | OpenID config (one-hour process cache), inline Base64 symmetric keys, RSA n/e keys, supported PS256/RS256/RS512/ES256 and HMAC validation, audiences, issuers, required claims, output token variables, clock skew, and unsigned tokens only when explicitly enabled. JWE `decryption-keys` are rejected at policy parse time because the simulator has no APIM certificate/private-key store. See [validate-jwt](https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy) |
| `authentication-basic` | Partial | - | Inbound policy sets and replaces `Authorization: Basic ...`; backend `auth_type: basic` also replaces caller authorization. See [authentication-basic](https://learn.microsoft.com/en-us/azure/api-management/authentication-basic-policy) |
| `authentication-certificate` | Partial | - | Policy and backend configuration are parsed; the local gateway uses simulator certificate marker headers because it has no APIM certificate store or mTLS client-certificate transport. See [authentication-certificate](https://learn.microsoft.com/en-us/azure/api-management/authentication-certificate-policy) |
| `authentication-managed-identity` | Partial | - | Sets `Authorization: Bearer <token>` and honors `resource`, static `client-id`, `output-token-variable-name`, and `ignore-error`. In the default `workload_identity.mode: signed` the token is a locally signed RS256 JWT (audience-granted, verifiable through the published `/.well-known/workload-identity/jwks.json`); `mode: demo` sends an opaque teaching token. Neither is a Microsoft Entra token. The sibling aifoundry-simulator validates the signed token (issuer, keys from the JWKS, audience, role assignment) in the [keyless AI gateway pairing](../examples/ai-gateway/README.md#go-keyless). No IMDS or Entra token endpoint, and a fresh token is minted per call (no token caching). Nested `send-request` and backend managed identity use the same adaptation. See [authentication-managed-identity](https://learn.microsoft.com/en-us/azure/api-management/authentication-managed-identity-policy) |
| `forward-request` | Partial | - | Applies `timeout` (default 300 s), `timeout-ms`, `follow-redirects`, `buffer-request-body`, `buffer-response` and `fail-on-error-status-code`. The effective backend section controls whether the backend is called. A config with no global policy document uses APIM's default global `<forward-request />`; a configured backend section without forwarding returns a simulator/APIM-consistent empty `200` response unless another policy supplies a response. The ordinary no-forward response is not specified by Learn. See [forward-request](https://learn.microsoft.com/en-us/azure/api-management/forward-request-policy) and [return-response](https://learn.microsoft.com/en-us/azure/api-management/return-response-policy) |
| `set-backend-service` | Yes | - | Supports `backend-id` and `base-url` overrides in inbound/backend. Service Fabric `sf-*` attributes are rejected at parse time because Service Fabric resolution is not implemented. See [set-backend-service](https://learn.microsoft.com/en-us/azure/api-management/set-backend-service-policy) |
| `cache-lookup` | Partial | - | Supports local internal cache; `prefer-external` is adapted to local cache and `external` is unsupported. The documented `vary-by-developer` and `vary-by-developer-groups` attributes are required; developer variation uses the subscription owner and group variation uses that owner's groups. Only GET is eligible, and requests with `Authorization` are skipped unless `allow-private-response-caching` is true. `downstream-caching-type` is limited to `none`, `private`, or `public`, with `must-revalidate` applied as documented. Microsoft documents GET-only eligibility but is silent on GET request bodies; the simulator follows the method check without an extra body exclusion. |
| `cache-store` | Partial | - | Supports local internal response cache for GET responses. The default stores only `200 OK`; `cache-response="true"` stores other response statuses too. `duration` is interpreted as seconds. |
| `cache-lookup-value` | Partial | - | Supports local internal value cache plus default-value; `prefer-external` is adapted and `external` is unsupported |
| `cache-store-value` | Partial | - | Stores to local in-memory value cache; `prefer-external` is adapted and `external` is unsupported. APIM stores asynchronously; the local adaptation writes synchronously without emulating latency. |
| `cache-remove-value` | Partial | - | Removes from local in-memory value cache; `prefer-external` is adapted and `external` is unsupported. Supports `fail-on-cache-removal-error`; the local dictionary has no removal failure path, so this option cannot fire locally. |
| `mock-response` | Partial | - | Valid in inbound, outbound, and on-error (outbound replaces the response). `status-code` and `content-type` select only a matching authored response representation; unmatched selections return no content. Matching examples are preferred, with simple JSON schema samples as a fallback ([mock-response](https://learn.microsoft.com/en-us/azure/api-management/mock-response-policy)) |
| `send-request` | Partial | - | Supports `new\|copy`, headers/body, timeout, ignore-error, evaluated response-variable names, managed identity, and certificate placeholder. `mode=new` requires `set-url` and `set-method`; outbound `mode=copy` does not copy the request body. The documented `<proxy>` child is rejected at parse time because the shared local HTTP client cannot apply per-policy proxies. Managed identity uses the same local signed JWT (or demo opaque token), not a real Microsoft Entra token. See [send-request](https://learn.microsoft.com/en-us/azure/api-management/send-request-policy) |
| `llm-token-limit` | Partial | - | Adapted: sliding-minute and quota-period windows, estimate/actual usage counting, Vertex `usageMetadata` plus OpenAI/Anthropic usage parsing, APIM JSON error envelopes with `Retry-After`, and retry/remaining headers. Local remaining-quota values are exact counters while Azure documents them as estimates; see [AI-GATEWAY.md](AI-GATEWAY.md) |
| `azure-openai-token-limit` | Partial | - | Alias of `llm-token-limit` |
| `llm-emit-token-metric` | Partial | - | Adapted: emits OTEL counter `apim.llm.tokens` with the documented `API Management` default namespace, evaluated dimension names, documented default dimensions, and at most five configured dimensions instead of Application Insights metrics |
| `azure-openai-emit-token-metric` | Partial | - | Alias of `llm-emit-token-metric` |
| `llm-semantic-cache-lookup`/`-store` | Partial | Adapted | Client of an embeddings backend (the sibling AI Foundry simulator locally): cosine distance against cached prompt vectors within `score-threshold`, `ignore-system-messages`, `max-message-count`, `<vary-by>` partitions, `duration` TTL, `cache-response`, once per policy section, `azure-openai-*` aliases. Vectors live in gateway memory instead of Azure Managed Redis; streamed requests skip the cache. See [AI-GATEWAY.md](AI-GATEWAY.md#llm-semantic-cache-lookup-and-llm-semantic-cache-store) |
| `llm-content-safety` | Partial | Adapted | Client of a Content Safety backend (the sibling AI Foundry simulator locally): inbound checks prompts with `text:analyze` per 10,000-character window and `text:shieldPrompt`; outbound checks completions per `window-size`/`window-overlap-size` window; categories, thresholds, `output-type` and blocklists are sent as configured; 403 when blocked or when the service cannot be reached, entering `on-error` with `Reason = ContentSafetyPolicyViolated` (inbound `Source = request-forwarder`, and for a prompt attack `Message = Content safety violation: attack detected`); an `on-error` section with no effect leaves the 403 unchanged. The inbound body is the one a live gateway sent on 2026-12-04; the outbound body is local because Microsoft documents none. `enforce-on-completions="true"` is rejected: add the policy to outbound instead. Backend header/query/basic credentials apply. See [llm-content-safety](https://learn.microsoft.com/en-us/azure/api-management/llm-content-safety-policy) and [core fragments](../examples/policy-fragments/README.md) |
| `emit-metric` | Partial | - | Adapted: emits the OTEL counter `apim.policy.metric` with double values (including zero), the documented `API Management` default namespace, evaluated dimension names, documented default dimensions, and at most five configured dimensions |
| `validate-content` | Partial | - | Size (refused with 400 in inbound and 502 in outbound, per the validation error table), content-type map, JSON well-formedness, and JSON Schema validation of request/response representations (required properties, additional properties, types, formats, patterns, minimums, and `$ref`/JSON-pointer definitions). Supports `schema-id`, `schema-ref`, `allow-additional-properties`, and `case-insensitive-property-names`; an explicit `schema-id` resolves the service-level schema of that ID first (`global_schemas` in config, `/apim/management/schemas`, or imported `azurerm_api_management_global_schema`), as Azure does, and falls back to the matched API's schemas. Validation records the documented `ApiSchema`, `MissingDefinition`, and `IncorrectMessage` error shapes and public responses. The validator is JSON Schema Draft 4 with an OpenAPI 3.0 `nullable` adaptation; full OpenAPI 3.1 dialect semantics are not modeled. XML and SOAP remain rejected at policy parse time. An outbound `prevent` enters `on-error` with `Reason = Response not allowed` and the private validation details in `context.LastError.Message`, while the public response stays generic As on a live gateway, an inbound request's content type must be declared on the operation; naming it in the policy, even with a `schema-id`, is not enough. A JSON request body with no schema to meet passes unread. An empty request body sent with a content type is held to the schema, and a comma after an object's last property is accepted. Saving a policy whose `schema-id` is not a service-level schema returns 400; a config file that names one still loads. Error text for malformed JSON matches Azure for the faults recorded from a live service, and is Python's for the rest. |
| `validate-parameters` | Partial | - | Required/unspecified headers, query, and operation-template path parameters with per-parameter overrides, declared type/schema value validation, and the documented multiple-values errors. JSON Schema parameter definitions use the matched API's `ApiSchemaConfig` store; unsupported parameter serialization styles are not modeled. A `prevent` refusal enters `on-error` |
| `validate-headers` | Partial | - | Response required/unspecified header checks against operation response metadata with per-header overrides, declared type/schema value validation, and the documented multiple-values errors. JSON Schema header definitions use the matched API's `ApiSchemaConfig` store. An outbound `prevent` is a `Response not allowed` error and enters `on-error` with the validation details in `context.LastError.Message`, while the public response stays the generic 502 |
| `validate-status-code` | Partial | - | Declared operation responses are always valid (a per-code override does not apply to them), then explicit codes, then the unspecified action; outbound `prevent` returns 502 to the client and to the cache, and enters `on-error` with `Reason = Response not allowed` and private validation details in `context.LastError.Message` |
| `log-to-eventhub` | No | - | Use observability stack |

## Backends

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Backend definitions | Yes | `azurerm_api_management_backend` | `backends` map incl. credentials import |
| Backend URL | Yes | - | `url` field |
| Basic auth | Yes | - | `auth_type: basic`; backend credentials replace a caller's `Authorization` header, matching [authentication-basic](https://learn.microsoft.com/en-us/azure/api-management/authentication-basic-policy) |
| Client cert auth | Partial | - | `auth_type: client_certificate`; local marker headers stand in for APIM's certificate transport |
| Managed identity | Partial | - | `auth_type: managed_identity`; sends `Authorization: Bearer <token>` using a locally signed RS256 JWT whose keys the gateway publishes at `/.well-known/workload-identity/jwks.json` (or an opaque token in `workload_identity.mode: demo`), not a real Microsoft Entra token. The [keyless AI gateway pairing](../examples/ai-gateway/README.md#go-keyless) shows aifoundry-simulator validating it. See [authentication-managed-identity](https://learn.microsoft.com/en-us/azure/api-management/authentication-managed-identity-policy) |
| Circuit breaker | Partial | - | Adapted per-member breaker on pool backends with `failureCondition.count`, `interval`, `statusCodeRanges`, `errorReasons`, `tripDuration`, and `acceptRetryAfter`; legacy `error_statuses` remains supported. Retry statuses outside the failure condition do not trip a breaker. See [backends](https://learn.microsoft.com/en-us/azure/api-management/backends) and ADR 0003 |
| Fault and latency injection | Yes | - | Simulator-only. `/apim/management/faults` rules make a backend call slow, answer with a 4xx/5xx status (optionally with `Retry-After`), fail to connect or time out, selected by backend and API with a seeded probability and a hit limit. The outcome takes the same path as a real backend failure: gateway retries, `retry`, circuit breakers, `on-error` and traces. See [fault injection](FAULT-INJECTION.md) |
| Load balancing | Partial | - | `type: pool` backends with deterministic weighted round-robin, priority failover, and cookie-based `session_affinity`; cookie attributes are adapted because Learn documents the mechanism but not the exact emitted value/attributes |

## Management Plane

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Management status | Yes | - | `/apim/management/status` |
| Management sign-in | Adapted | Entra ID client credentials | `control_plane.local_clients` exchange a secret at `/apim/oauth2/v2.0/token` for a bearer token with roles (`reader`, `operator`, `contributor`, `content-editor`) and per-API or per-workspace grants |
| Management summary | Yes | - | `/apim/management/summary` |
| API CRUD | Yes | `azurerm_api_management_api` | `/apim/management/apis` |
| OpenAPI import via management API | Partial | `azurerm_api_management_api` | `/apim/management/apis/{api_id}/import`; bounded projection includes operations, parameters, schemas, representations, examples, and reimport policy matching. Accepts OpenAPI 2 JSON and 3.0.x through 3.0.3; OpenAPI 3.1 is outside the contract until explicitly implemented |
| Operation CRUD | Yes | `azurerm_api_management_api_operation` | `/apim/management/apis/{api_id}/operations` |
| Product CRUD | Yes | `azurerm_api_management_product` | `/apim/management/products` |
| Workspaces | Adapted | `azurerm_api_management_workspace` | `/apim/management/workspaces` and `/apim/management/workspace-gateways`; workspace-owned APIs, products, subscriptions, named values, backends and fragments, a workspace policy scope, host-based workspace gateways and cross-workspace reference checks. See [WORKSPACES.md](WORKSPACES.md) |
| Backend CRUD | Yes | `azurerm_api_management_backend` | `/apim/management/backends` |
| Named value CRUD | Yes | `azurerm_api_management_named_value` | `/apim/management/named-values` |
| API schema inspection | Yes | `azurerm_api_management_api_schema` | `/apim/management/apis/{api_id}/schemas` and `/apim/management/apis/{api_id}/schemas/{schema_id}`; the supported JSON Schema subset is also used by validation policies |
| API revision CRUD | Partial | `azurerm_api_management_api` | `/apim/management/apis/{api_id}/revisions`; management-created snapshots support independent definitions, policies, revision URLs, offline state and current-revision promotion; imported metadata alone remains collapsed |
| API release CRUD | Partial | `azurerm_api_management_api_release` | `/apim/management/apis/{api_id}/releases`; releases promote saved revisions and expose local consumer change-log notes |
| API version set CRUD | Yes | `azurerm_api_management_api_version_set` | `/apim/management/api-version-sets` |
| Logger inspection | Yes | `azurerm_api_management_logger` | `/apim/management/loggers` and `/apim/management/loggers/{logger_id}` |
| Diagnostic inspection | Yes | `azurerm_api_management_diagnostic` | `/apim/management/diagnostics` and `/apim/management/diagnostics/{diagnostic_id}` |
| Policy fragment CRUD | Yes | - | `/apim/management/policy-fragments` |
| User CRUD | Partial | `azurerm_api_management_user` | `/apim/management/users`; password and confirmation flows remain descriptive only |
| Group CRUD | Partial | `azurerm_api_management_group` | `/apim/management/groups` |
| Group-user link CRUD | Yes | `azurerm_api_management_group_user` | `/apim/management/groups/{group_id}/users` |
| Product-group link CRUD | Yes | `azurerm_api_management_product_group` | `/apim/management/products/{product_id}/groups` |
| Tag inspection and CRUD | Yes | `azurerm_api_management_tag` | `/apim/management/tags` plus nested API/product/operation tag link endpoints |
| Policy inspection/update | Yes | - | `/apim/management/policies/{scope_type}/{scope_name}` |
| Replay | Yes | - | `/apim/management/replay` |
| Reset | Yes | - | `POST /apim/management/reset`; needs a service-wide `contributor` token. See [reset without a restart](LOCAL-LIFECYCLE.md#reset-without-a-restart) |
| Fault rules | Yes | - | `GET`, `PUT` and `DELETE /apim/management/faults`; runtime state, never written to the config file. See [fault injection](FAULT-INJECTION.md) |
| Subscription CRUD | Yes | `azurerm_api_management_subscription` | List, create, update, delete, and rotate via API; payloads expose `scope`, `api_id`, `all_apis`, `service_scoped`, and existing product fields |
| Config import | Yes | - | Terraform/OpenTofu JSON import via management API and `make import-tofu` |
| Git integration | No | `azurerm_api_management.management.git_configuration_enabled` | Use GitOps |

## Observability

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Correlation ID | Yes | - | `X-Correlation-Id` header |
| Debug credentials | Yes | - | `listDebugCredentials`, `Apim-Debug-Authorization`, `Apim-Trace-Id`, `listTrace` |
| Trace header | Local only | - | `X-Apim-Trace: true`, only with `trace_allow_unauthenticated`; Azure has retired its `Ocp-Apim-Trace` header |
| Trace lookup | Yes | - | `/apim/trace/{id}` |
| Trace summaries | Yes | - | `/apim/management/traces` |
| Logger resources | Partial | `azurerm_api_management_logger` | Imported and exposed read-only; sink configuration is descriptive only |
| Diagnostic resources | Adapted | `azurerm_api_management_diagnostic`, `azurerm_api_management_api_diagnostic` | `applicationinsights` and `azuremonitor` diagnostics at service or API scope, imported or written through `/apim/management/diagnostics` and `/apim/management/apis/{api_id}/diagnostics`. Sampling, always-log-errors, client IP, correlation protocol, verbosity, headers and body bytes at the four stages, and masking shape local telemetry. See [diagnostic logging](DIAGNOSTIC-LOGGING.md) |
| Forwarded-header trace fields | Yes | - | `incoming_host`, `forwarded_host`, `forwarded_proto`, `forwarded_for`, `client_ip`, `upstream_url` |
| Policy execution trace | Yes | - | Includes policy steps, variable writes, JWT validation, send-request activity, selected backend, cache/throttle actions |
| Application Insights | Adapted | `azurerm_api_management.application_insights` | Request telemetry shaped by the diagnostic goes to an in-memory store at `/apim/management/monitoring/telemetry`, not to Application Insights. Use the OTEL stacks for dashboards |
| Diagnostic logs | Adapted | `azurerm_api_management_diagnostic` | The `azuremonitor` diagnostic records to the same local telemetry store with `destination: azuremonitor`. Container logs and OTEL remain the runtime logs |
| Analytics | Adapted | N/A | Console page and `/apim/management/monitoring/analytics`: Azure's Reports API columns and status rules over the latest 5,000 calls, by API, operation, product, subscription and user. No geography |
| Metrics | Adapted | N/A | Console page and `/apim/management/monitoring/metric-series`: `Requests`, `Duration` and `BackendDuration` with Azure's aggregations and dimensions. No capacity, Event Hub or WebSocket metrics |
| Gateway logs | Adapted | N/A | Console page and `/apim/management/monitoring/gateway-logs`: a subset of the `ApiManagementGatewayLogs` columns, without query strings, headers or bodies. No KQL |
| `trace` policy | Yes | - | `source`, `severity` (`verbose`, `information`, `error`), `message` and `metadata`, in every section. Messages appear in the request trace, and in telemetry when at or above the diagnostic's verbosity. See [trace](https://learn.microsoft.com/en-us/azure/api-management/trace-policy) |

## Named Values / Secrets

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Named values | Yes | `azurerm_api_management_named_value` | `{{name}}` references are substituted in policy attributes and text before execution; unknown references are rejected at config load, management save, and Terraform/OpenTofu import. Values are single-pass and cannot nest ([named values](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-properties)) |
| Secret values | Yes | - | Masked in traces |
| Key Vault refs | Partial | - | Imported and resolved via local env overrides (`APIM_NAMED_VALUE_*`) |

## Developer Console

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Operator console | Yes | N/A | [`ui/`](../ui/) Vite + React app |
| Policy editor | Yes | N/A | Uses management policy endpoints |
| Trace viewer | Yes | N/A | Uses trace lookup and trace summary endpoints |
| Replay console | Yes | N/A | Uses management replay endpoint |
| Subscription key inspection/rotation | Yes | N/A | Uses management subscription endpoints |
| Subscription approval queue | Yes | N/A | Approve/reject submitted subscriptions from the console |

## Developer Portal

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| Consumer catalog | Adapted | N/A | `/apim/portal` static page plus JSON endpoints; enable with `portal.enabled` |
| Product visibility by group | Adapted | `azurerm_api_management_product_group` | Products with no group links are visible to all portal users |
| Subscription sign-up | Adapted | N/A | `POST /apim/portal/subscriptions`; lands `submitted` when the product requires approval |
| Try-it console | Adapted | N/A | Calls the gateway with a chosen subscription key; no parameter substitution UI |
| Portal identity | Adapted | N/A | Acting user is a config-defined user in `X-Apim-Portal-User`; there is no sign-in |
| Portal pages, theming and media | Adapted | - | Local draft and publish workflow at `/apim/portal/editor`; no custom widgets or Azure portal content import |

## Certificates

| Feature | Simulator | Terraform Resource | Notes |
|---------|-----------|-------------------|-------|
| CA certificates | Partial | `azurerm_api_management_certificate` | Trusted cert config |
| Client certificates | Partial | - | Via proxy headers; each trusted identity requires all configured thumbprint/subject/issuer claims to match exactly, while identities are ORed. The `validate-client-certificate` policy's certificate-chain, revocation, and validity attributes are not yet implemented |
| Gateway certificates | No | `azurerm_api_management_gateway_certificate_authority` | Use TLS terminator |

## Not Planned

These features are explicitly out of scope for the simulator:

- Azure's own developer portal content and widgets (`azurerm_api_management_portal_*`); the simulator has its own portal at `/apim/portal`
- Importing email templates and notification recipients from Terraform (`azurerm_api_management_email_template`, `azurerm_api_management_notification_*`); set them in the [gateway config](EMAIL-NOTIFICATIONS.md)
- External cache backends for `cache-*` policies
- `quota-by-key` bandwidth enforcement
- Tag descriptions
