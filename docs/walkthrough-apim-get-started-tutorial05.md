# APIM Simulator Walkthrough: Tutorial 05

Generated from a live run against the local repository.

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
