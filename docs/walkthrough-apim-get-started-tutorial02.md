# APIM Simulator Walkthrough: Tutorial 02

Generated from a live run against the local repository.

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
