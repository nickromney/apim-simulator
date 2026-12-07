# APIM Simulator Walkthrough: Tutorial 08

Generated from a live run against the local repository.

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
