# APIM Simulator Walkthrough: Tutorial 07

Generated from a live run against the local repository.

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
