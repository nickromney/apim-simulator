# APIM Simulator Walkthrough: Tutorial 11

Generated from a live run against the local repository.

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
