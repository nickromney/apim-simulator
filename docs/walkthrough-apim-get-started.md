# APIM Simulator Walkthrough: APIM Get-Started Tutorial Mirror

*2026-12-07T16:26:31Z*

This walkthrough runs every mirrored tutorial script under `docs/tutorials/apim-get-started/` with both `--setup` and `--verify`. The scripts already emit the closest local equivalent to each Microsoft Learn step, so the captured outputs here are the most direct proof that the tutorial mirror still behaves as documented.

## Tutorial 01
Companion script: [tutorial01.sh](tutorials/apim-get-started/tutorial01.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial01.sh --setup
./docs/tutorials/apim-get-started/tutorial01.sh --verify

```

```output
Starting tutorial 01 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Importing unchanged Microsoft tutorial Petstore fixture (OpenAPI 3.0.4)
{
  "api_id": "petstore",
  "path": "petstore",
  "operations": [
    "addpet",
    "createuser",
    "createuserswithlistinput",
    "deleteorder",
    "deletepet",
    "deleteuser",
    "findpetsbystatus",
    "findpetsbytags",
    "getinventory",
    "getorderbyid",
    "getpetbyid",
    "getuserbyname",
    "loginuser",
    "logoutuser",
    "placeorder",
    "updatepet",
    "updatepetwithform",
    "updateuser",
    "uploadfile"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 19,
    "upstream_base_url": null,
    "diagnostics": [
      "OpenAPI 3.0.4 is accepted as a local extension to the documented Azure 3.0.3 import subset."
    ]
  }
}

Creating subscription 'tutorial-all-apis' for all APIs

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial01.sh --verify to validate the imported API.
Verifying imported API metadata
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/apis/tutorial-api"
{
  "id": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "path": "tutorial-api",
  "upstream_base_url": "http://mock-backend:8080/api"
}

Verifying imported API routes
$ curl -sS -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" "http://localhost:8000/tutorial-api/health"
{
  "path": "/api/health",
  "status": "ok"
}

$ curl -sS -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" "http://localhost:8000/tutorial-api/echo"
{
  "body": "",
  "method": "GET",
  "ok": true,
  "path": "/api/echo"
}

Verifying unchanged Microsoft tutorial Petstore import
{
  "find_by_status_template": "/pet/findByStatus?status={status}",
  "id": "petstore",
  "operation_count": 19,
  "path": "petstore",
  "upstream_base_url": "http://mock-backend:8080/api/v3"
}
GET http://localhost:8000/petstore/pet/findByStatus?status=pending
GET http://localhost:8000/petstore/pet/findByTags?tags=cat&tags=dog
{
  "pending_ids": [
    1
  ],
  "pending_statuses": [
    "pending"
  ],
  "tag_ids": [
    1,
    2,
    3
  ]
}

```

## Tutorial 02
Companion script: [tutorial02.sh](tutorials/apim-get-started/tutorial02.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial02.sh --setup
./docs/tutorials/apim-get-started/tutorial02.sh --verify

```

```output
Starting tutorial 02 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating product 'tutorial-product'
{
  "id": "tutorial-product",
  "name": "Tutorial Product",
  "require_subscription": true,
  "state": "not_published",
  "subscription_count": 0
}

{
  "unpublished_product_hidden": true
}
Attaching API 'tutorial-api' to product 'tutorial-product'
{
  "id": "tutorial-api",
  "path": "tutorial-api",
  "products": [
    "tutorial-product"
  ]
}

Publishing product 'tutorial-product' for developer discovery
{
  "published_product_visible": true
}
Creating subscription 'tutorial-sub'
{
  "id": "tutorial-sub",
  "name": "tutorial-sub",
  "primary_key": "tutorial-key",
  "products": [
    "tutorial-product"
  ]
}

Rehearsing legal terms and subscription limits on a separate product
{
  "status_code": 400,
  "terms_required": true
}
{
  "id": "demo-dev-tutorial-product-signup",
  "state": "active"
}
{
  "limit_enforced": true,
  "status_code": 409
}

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial02.sh --verify to validate product access.
Verifying product and subscription metadata
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/products/tutorial-product"
{
  "id": "tutorial-product",
  "require_subscription": true,
  "state": "published",
  "subscription_count": 1
}
{
  "published_product_visible": true
}
{
  "has_terms": true,
  "state": "published",
  "subscriptions_limit": 1
}
{
  "signup_state": "active"
}

$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/subscriptions/tutorial-sub"
{
  "id": "tutorial-sub",
  "primary_key": "tutorial-key",
  "products": [
    "tutorial-product"
  ],
  "state": "active"
}

Verifying subscription-backed access
$ curl -i "http://localhost:8000/tutorial-api/health"
{
  "message": "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API.",
  "status_code": 401
}

$ curl -sS -H "Ocp-Apim-Subscription-Key: tutorial-key" "http://localhost:8000/tutorial-api/health"
{
  "path": "/api/health",
  "status": "ok"
}

```

## Tutorial 03
Companion script: [tutorial03.sh](tutorials/apim-get-started/tutorial03.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial03.sh --setup
./docs/tutorials/apim-get-started/tutorial03.sh --verify

```

```output
Starting tutorial 03 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Creating subscription 'tutorial-all-apis' for all APIs
Creating blank API 'mock-only'
{
  "id": "mock-only",
  "path": "mock-only",
  "upstream_base_url": "http://example.invalid"
}

Adding operation 'test-call' with an authored example response
{
  "example_name": "ok",
  "id": "test-call",
  "method": "GET",
  "url_template": "/test"
}

Enabling mock-response on 'mock-only:test-call'
{
  "contains_mock_response": true,
  "scope_name": "mock-only:test-call",
  "scope_type": "operation"
}

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial03.sh --verify to validate the mocked response.
Verifying mocked response
$ curl -sS -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" "http://localhost:8000/mock-only/test"
{
  "sampleField": "test"
}

```

## Tutorial 04
Companion script: [tutorial04.sh](tutorials/apim-get-started/tutorial04.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial04.sh --setup
./docs/tutorials/apim-get-started/tutorial04.sh --verify

```

```output
Starting tutorial 04 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d --force-recreate apim-simulator mock-backend
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating product 'tutorial-product'
Attaching API 'tutorial-api' to product 'tutorial-product'
Creating subscription 'tutorial-sub'
Applying transform and rate-limit policy to 'tutorial-api'
{
  "contains_custom_header": true,
  "contains_rate_limit": true,
  "scope_name": "tutorial-api",
  "scope_type": "api"
}

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial04.sh --verify to validate the policy behaviour.
Verifying transform and throttling
$ curl -i -H "Ocp-Apim-Subscription-Key: tutorial-key" "http://localhost:8000/tutorial-api/health"
{
  "custom_header": "My custom value",
  "path": "/api/health",
  "status": "ok",
  "status_code": 200
}

$ curl -i -H "Ocp-Apim-Subscription-Key: tutorial-key" "http://localhost:8000/tutorial-api/health"
{
  "body_status_code": 429,
  "rate_limit_message": true,
  "retry_after_present": true,
  "status_code": 429
}

Waiting 16 seconds to verify the 15-second rate-limit renewal
{
  "custom_header": "My custom value",
  "path": "/api/health",
  "status": "ok",
  "status_code": 200
}

```

## Tutorial 05
Companion script: [tutorial05.sh](tutorials/apim-get-started/tutorial05.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial05.sh --setup
./docs/tutorials/apim-get-started/tutorial05.sh --verify

```

```output
Starting tutorial 05 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
  - ./compose.otel.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    -f ./compose.otel.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Waiting for Grafana health at https://lgtm.apim.127.0.0.1.sslip.io:8443/api/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating product 'tutorial-product'
Attaching API 'tutorial-api' to product 'tutorial-product'
Creating subscription 'tutorial-sub'
Sending traced sample traffic
{
  "status_code": 200,
  "trace_id_present": true
}

{
  "status_code": 200,
  "trace_id_present": true
}

Monitoring: metrics, activity/resource logs and local alert action group verified
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial05.sh --verify to validate the observability surfaces.
Monitoring: metrics, activity/resource logs and local alert action group verified
Verifying observability surfaces
$ curl -sS "https://lgtm.apim.127.0.0.1.sslip.io:8443/api/health"
{
  "database": "ok"
}

$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/traces"
{
  "matching_traces": [
    {
      "correlation_id": "tutorial05-health",
      "status": 200,
      "upstream_url": "http://mock-backend:8080/api/health"
    },
    {
      "correlation_id": "tutorial05-echo",
      "status": 200,
      "upstream_url": "http://mock-backend:8080/api/echo"
    }
  ]
}

Verifying exported gateway metrics, logs, and traces
Grafana healthy: version=12.4.2
APIM metrics visible: 18 series
Loki services: apim-simulator
Tempo services: apim-simulator
otel verification passed
```

## Tutorial 06
Companion script: [tutorial06.sh](tutorials/apim-get-started/tutorial06.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial06.sh --setup
./docs/tutorials/apim-get-started/tutorial06.sh --verify

```

```output
Starting tutorial 06 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating product 'tutorial-product'
Attaching API 'tutorial-api' to product 'tutorial-product'
Creating subscription 'tutorial-sub'
Requesting a trace-enabled call
{
  "status_code": 200,
  "trace_id_present": true
}

Debug: scoped credentials, trace lookup, wrong API and expiry verified; response body preserved
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial06.sh --verify to validate the stored trace.
Debug: scoped credentials, trace lookup, wrong API and expiry verified; response body preserved
Verifying stored trace details
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/traces"
{
  "matching_traces": 1
}

$ curl -sS "http://localhost:8000/apim/trace/<trace-id>"
{
  "correlation_id": "tutorial06-health",
  "status": 200,
  "upstream_url": "http://mock-backend:8080/api/health"
}

```

## Tutorial 07
Companion script: [tutorial07.sh](tutorials/apim-get-started/tutorial07.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial07.sh --setup
./docs/tutorials/apim-get-started/tutorial07.sh --verify

```

```output
Starting tutorial 07 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d --force-recreate apim-simulator mock-backend
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating subscription 'tutorial-all-apis' for all APIs

Keeping revision 1 current while preparing revision 2
{
  "description": "Initial revision",
  "id": "1",
  "is_current": true,
  "is_online": true
}

{
  "description": "Added test operation",
  "id": "2",
  "is_current": false,
  "source_api_id": "service/apim-simulator/apis/tutorial-api;rev=1"
}

Verifying isolation before release: only revision 2 has POST /test
POST http://localhost:8000/tutorial-api/test
{
  "sampleField": null,
  "status_code": 404
}
POST http://localhost:8000/tutorial-api;rev=1/test
{
  "sampleField": null,
  "status_code": 404
}
POST http://localhost:8000/tutorial-api;rev=2/test
{
  "sampleField": "revision-two",
  "status_code": 200
}
GET http://localhost:8000/tutorial-api;rev=1/health (original revision remains online)
{
  "status_code": 200
}

Creating release 'public'
{
  "api_id": "service/apim-simulator/apis/tutorial-api;rev=2",
  "id": "public",
  "revision": "2"
}

Verifying release promotion on the default URL
POST http://localhost:8000/tutorial-api/test
{
  "sampleField": "revision-two",
  "status_code": 200
}

Taking revision 1 offline
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial07.sh --verify to validate revision routing.
Verifying revision metadata
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/apis/tutorial-api"
{
  "id": "tutorial-api",
  "release_ids": [
    "public"
  ],
  "revision": "2",
  "revision_ids": [
    "1",
    "2"
  ]
}

$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/apis/tutorial-api/revisions"
{
  "revisions": [
    {
      "id": "1",
      "is_current": false
    },
    {
      "id": "2",
      "is_current": true
    }
  ]
}

$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/apis/tutorial-api/releases"
{
  "releases": [
    {
      "id": "public",
      "revision": "2"
    }
  ]
}

Verifying current, explicit, offline, and unknown revision routes
POST http://localhost:8000/tutorial-api/test
{
  "sampleField": "revision-two",
  "status_code": 200
}
POST http://localhost:8000/tutorial-api;rev=2/test
{
  "sampleField": "revision-two",
  "status_code": 200
}
POST http://localhost:8000/tutorial-api;rev=1/test
{
  "sampleField": null,
  "status_code": 404
}
POST http://localhost:8000/tutorial-api;rev=999/test
{
  "sampleField": null,
  "status_code": 404
}
GET http://localhost:8000/tutorial-api;rev=1/health (offline revision)
{
  "status_code": 404
}

```

## Tutorial 08
Companion script: [tutorial08.sh](tutorials/apim-get-started/tutorial08.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial08.sh --setup
./docs/tutorials/apim-get-started/tutorial08.sh --verify

```

```output
Starting tutorial 08 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Creating subscription 'tutorial-all-apis' for all APIs
Creating a published product and an unversioned source API
Cloning the source into version v2; the source remains Original
{
  "api_version": "v2",
  "id": "path-versioned-v2",
  "operation_ids": [
    "echo"
  ],
  "products": [
    "version-tutorial-product"
  ]
}

Creating version set 'public'
{
  "id": "public",
  "version_header_name": "x-api-version",
  "versioning_scheme": "Header"
}

Creating versioned APIs
{
  "api_version": "v1",
  "id": "versioned-v1",
  "path": "versioned"
}

{
  "api_version": "v2",
  "id": "versioned-v2",
  "path": "versioned"
}

Added the echo operation to both versions

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial08.sh --verify to validate version routing.
Verifying Original and cloned Path version
{
  "api_version": null,
  "api_version_set": "tutorial-path-versions",
  "id": "path-versioned-original",
  "version_description": "Original"
}
{
  "path": "/api/echo",
  "status_code": 200,
  "x_version": null
}
{
  "path": "/api/echo",
  "status_code": 200,
  "x_version": "v2"
}
{
  "api_ids": [
    "path-versioned-original",
    "path-versioned-v2"
  ],
  "product_id": "version-tutorial-product"
}

Verifying version routing
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/api-version-sets/public"
{
  "id": "public",
  "version_header_name": "x-api-version"
}

$ curl -i -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" -H "x-api-version: v1" "http://localhost:8000/versioned/echo"
{
  "path": "/api/echo",
  "status_code": 200,
  "x_version": null
}

$ curl -i -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" -H "x-api-version: v2" "http://localhost:8000/versioned/echo"
{
  "path": "/api/echo",
  "status_code": 200,
  "x_version": "v2"
}

```

## Tutorial 09
Companion script: [tutorial09.sh](tutorials/apim-get-started/tutorial09.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial09.sh --setup
./docs/tutorials/apim-get-started/tutorial09.sh --verify

```

```output
Starting tutorial 09 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
  - ./compose.ui.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    -f ./compose.ui.yml \
    up -d
Waiting for gateway health at http://localhost:8000/apim/health
Waiting for operator console at http://localhost:3007
Creating approval-gated product 'portal-premium'
{
  "approval_required": true,
  "id": "portal-premium",
  "state": "published"
}

Creating API 'portal-hello' attached to 'portal-premium'
{
  "id": "portal-hello",
  "path": "portal-hello",
  "products": [
    "portal-premium"
  ]
}

Adding a health operation so the portal try-it console has a target

Creating a clean draft and publishing the baseline
Uploading a PNG to the draft media library
Anonymous draft image: HTTP 404
Saving draft title, styles, logo, and a new page
{
  "draft_visible": true,
  "status_code": 200
}
{
  "draft_private": true
}
Publishing the saved draft
Anonymous published image: HTTP 200

Requesting a subscription from the portal as 'demo-dev'
$ curl -sS -X POST -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/subscriptions" --data '{"product_id":"portal-premium"}'
{
  "id": "demo-dev-portal-premium",
  "primary_key": "sub-demo-dev-portal-premium-primary",
  "state": "submitted"
}

A submitted subscription cannot call the API yet
$ curl -i -H "Ocp-Apim-Subscription-Key: sub-demo-dev-portal-premium-primary" "http://localhost:8000/portal-hello/health"
{
  "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
  "status_code": 401
}

Approving the subscription as the operator
{
  "id": "demo-dev-portal-premium",
  "state": "active"
}

The approved subscription can call the API
{
  "path": "/api/health",
  "status": "ok"
}

Portal page is available at http://localhost:8000/apim/portal
Portal editor is available at http://localhost:8000/apim/portal/editor
Operator console is available at http://localhost:3007

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial09.sh --verify to validate the portal loop.
Verifying the customized and published developer portal
{
  "accent_color": "#663399",
  "body_font": "serif",
  "button_radius": "pill",
  "button_style": "outline",
  "heading_font": "monospace",
  "page": "getting-started",
  "site_title": "Tutorial Developer Portal",
  "theme": "dark"
}
Anonymous published image: HTTP 200
{
  "page_visible": true,
  "status_code": 200
}
$ curl -i "http://localhost:8000/apim/portal"
{
  "status_code": 200,
  "styles_visible": true
}

$ curl -sS -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/catalog"
{
  "api_ids": [
    "portal-hello"
  ],
  "approval_required": true,
  "product_id": "portal-premium"
}

$ curl -sS -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/subscriptions"
{
  "id": "demo-dev-portal-premium",
  "state": "active"
}

$ curl -sS -H "Ocp-Apim-Subscription-Key: sub-demo-dev-portal-premium-primary" "http://localhost:8000/portal-hello/health"
{
  "path": "/api/health",
  "status": "ok"
}

```

## Tutorial 10
Companion script: [tutorial10.sh](tutorials/apim-get-started/tutorial10.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial10.sh --setup
./docs/tutorials/apim-get-started/tutorial10.sh --verify

```

```output
Starting tutorial 10 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Running Bruno CLI: import, edit settings/policies, three calls, throttling, export
00-get-management-token (200 OK) - 77 ms
Tests
   ✓ Get management token
01-remove-previous-demo-subscription (404 Not Found) - 4 ms
Tests
   ✓ Remove previous demo subscription
02-import-openapi (200 OK) - 4 ms
Tests
   ✓ Import OpenAPI
03-create-published-product (200 OK) - 5 ms
Tests
   ✓ Create published product
04-edit-api-settings-and-attach-product (200 OK) - 5 ms
Tests
   ✓ Edit API settings and attach product
05-create-scoped-subscription (200 OK) - 6 ms
Tests
   ✓ Create scoped subscription
06-apply-custom-header-and-rate-limit (200 OK) - 6 ms
Tests
   ✓ Apply custom header and rate limit
07-test-gateway-call-1 (200 OK) - 56 ms
Tests
   ✓ Test gateway call 1
08-test-gateway-call-2 (200 OK) - 5 ms
Tests
   ✓ Test gateway call 2
09-test-gateway-call-3 (200 OK) - 4 ms
Tests
   ✓ Test gateway call 3
10-verify-throttling (429 Too Many Requests) - 2 ms
Tests
   ✓ Verify throttling
11-export-reusable-openapi (200 OK) - 3 ms
Tests
   ✓ Export reusable OpenAPI

📊 Execution Summary
┌───────────────┬────────────────┐
│ Metric        │     Result     │
├───────────────┼────────────────┤
│ Status        │     ✓ PASS     │
├───────────────┼────────────────┤
│ Requests      │ 12 (12 Passed) │
├───────────────┼────────────────┤
│ Tests         │     12/12      │
├───────────────┼────────────────┤
│ Assertions    │      0/0       │
├───────────────┼────────────────┤
│ Duration (ms) │      824       │
└───────────────┴────────────────┘
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial10.sh --verify to repeat the Bruno workflow.
Running Bruno CLI: import, edit settings/policies, three calls, throttling, export
00-get-management-token (200 OK) - 13 ms
Tests
   ✓ Get management token
01-remove-previous-demo-subscription (200 OK) - 7 ms
Tests
   ✓ Remove previous demo subscription
02-import-openapi (200 OK) - 6 ms
Tests
   ✓ Import OpenAPI
03-create-published-product (200 OK) - 5 ms
Tests
   ✓ Create published product
04-edit-api-settings-and-attach-product (200 OK) - 6 ms
Tests
   ✓ Edit API settings and attach product
05-create-scoped-subscription (200 OK) - 7 ms
Tests
   ✓ Create scoped subscription
06-apply-custom-header-and-rate-limit (200 OK) - 7 ms
Tests
   ✓ Apply custom header and rate limit
07-test-gateway-call-1 (200 OK) - 9 ms
Tests
   ✓ Test gateway call 1
08-test-gateway-call-2 (200 OK) - 11 ms
Tests
   ✓ Test gateway call 2
09-test-gateway-call-3 (200 OK) - 6 ms
Tests
   ✓ Test gateway call 3
10-verify-throttling (429 Too Many Requests) - 5 ms
Tests
   ✓ Verify throttling
11-export-reusable-openapi (200 OK) - 4 ms
Tests
   ✓ Export reusable OpenAPI

📊 Execution Summary
┌───────────────┬────────────────┐
│ Metric        │     Result     │
├───────────────┼────────────────┤
│ Status        │     ✓ PASS     │
├───────────────┼────────────────┤
│ Requests      │ 12 (12 Passed) │
├───────────────┼────────────────┤
│ Tests         │     12/12      │
├───────────────┼────────────────┤
│ Assertions    │      0/0       │
├───────────────┼────────────────┤
│ Duration (ms) │      736       │
└───────────────┴────────────────┘
```

## Tutorial 11
Companion script: [tutorial11.sh](tutorials/apim-get-started/tutorial11.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial11.sh --setup
./docs/tutorials/apim-get-started/tutorial11.sh --verify

```

```output
Starting tutorial 11 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Importing OpenAPI source into API 'tutorial-api'
{
  "api_id": "tutorial-api",
  "path": "tutorial-api",
  "operations": [
    "echo",
    "health"
  ],
  "import": {
    "format": "openapi+json",
    "operation_count": 2,
    "upstream_base_url": null,
    "diagnostics": []
  }
}

Creating inventory that is worth exporting
Exporting simulator inventory to /tmp/apim-simulator-tutorial11
Wrote /tmp/apim-simulator-tutorial11/summary.json
Wrote /tmp/apim-simulator-tutorial11/apis.json

API Center: continuous create/edit/delete synchronization, definitions, unlink and relink verified
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial11.sh --verify to validate the exported inventory inputs.
API Center: continuous create/edit/delete synchronization, definitions, unlink and relink verified
Verifying exported inventory inputs
$ TOKEN=$(curl -sS -X POST "http://localhost:8000/apim/oauth2/v2.0/token" -d grant_type=client_credentials --data-urlencode "client_id=$APIM_CLIENT_ID" --data-urlencode "client_secret=$APIM_CLIENT_SECRET" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/summary"
{
  "api_ids": [
    "default",
    "portal-demo",
    "tutorial-api"
  ],
  "counts": {
    "api_releases": 1,
    "api_revisions": 2,
    "api_version_sets": 1,
    "apis": 3,
    "products": 3,
    "subscriptions": 1
  }
}

$ curl -sS -H "Authorization: Bearer $TOKEN" "http://localhost:8000/apim/management/apis"
{
  "api_ids": [
    "default",
    "portal-demo",
    "tutorial-api"
  ],
  "paths": [
    "api",
    "demo",
    "tutorial-api"
  ]
}

```
