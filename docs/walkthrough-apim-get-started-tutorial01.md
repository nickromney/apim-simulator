# APIM Simulator Walkthrough: Tutorial 01

Generated from a live run against the local repository.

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
