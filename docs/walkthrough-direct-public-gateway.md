# APIM Simulator Walkthrough: Direct Public Gateway

Generated from a live run against the local repository.

`make up` is the smallest APIM-shaped path: gateway, mock backend, and the management surface on `localhost:8000`.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 60); do
  curl -fsS http://localhost:8000/apim/health >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.public.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:03:42 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "af9a85c1de43",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.compose.version=5.8.1,com.docker.dhi.compliance=cis,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.release=2024-10-07,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.entitlement=public,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.project=apim-simulator,com.docker.compose.service=apim-simulator,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.depends_on=mock-backend:service_started:false,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.package-manager=,com.docker.dhi.variant=runtime,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.config-hash=0c6d416a08429c2f2a46f38e2ed6fbedf69d8185651c7560380e180c82012a94,com.docker.compose.container-number=1,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-apim-simulator-1",
    "Names": "apim-simulator-apim-simulator-1",
    "Networks": "apim-simulator_apim",
    "Ports": "127.0.0.1:8000->8000/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 8000,
        "TargetPort": 8000,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second (healthy)"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:03:42 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "23af94988287",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,com.docker.compose.service=mock-backend,com.docker.dhi.compliance=cis,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.entitlement=public,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.depends_on=,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.compose.version=5.8.1,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,desktop.docker.io/ports.scheme=v2,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.oneoff=False,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.package-manager=,com.docker.dhi.variant=runtime,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.container-number=1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-mock-backend-1",
    "Names": "apim-simulator-mock-backend-1",
    "Networks": "apim-simulator_apim",
    "Ports": "8080/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 0,
        "TargetPort": 8080,
        "URL": ""
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "mock-backend",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"nginx -g 'daemon of…\"",
    "CreatedAt": "2026-12-07 15:03:42 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "a93b0f3bc47c",
    "Image": "apim-simulator-ui:latest",
    "Labels": "com.docker.compose.container-number=1,com.docker.compose.depends_on=apim-simulator:service_started:false,com.docker.compose.image=sha256:26f7a5e130e9154361c4c7dd2bd9a363dbde0e421740169de5d658208b73a1c2,com.docker.compose.project.working_dir=.,com.docker.compose.service=ui,com.docker.dhi.compliance=cis,com.docker.dhi.variant=runtime,desktop.docker.io/ports/8080/tcp=127.0.0.1:3007,com.docker.dhi.chain-id=sha256:12d6f6bfdcac60cd53148007d8b5ee2c5a827f82ad0a8568232264eb95b6f5e2,com.docker.dhi.created=2026-02-05T05:17:44Z,com.docker.dhi.flavor=,com.docker.dhi.package-manager=,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/nginx,com.docker.dhi.version=1.29.5-debian13,com.docker.dhi.date.release=2025-06-24,com.docker.compose.config-hash=12581ad5d92ee3a0d22432454cf13587d52cc8918eb41f7ac9e3b2560a9da045,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.dhi.definition=image/nginx/debian-13/mainline,com.docker.dhi.title=Nginx mainline,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.compose.version=5.8.1,com.docker.dhi.distro=debian-13,com.docker.dhi.name=dhi/nginx,desktop.docker.io/ports.scheme=v2",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-ui-1",
    "Names": "apim-simulator-ui-1",
    "Networks": "apim-simulator_default",
    "Ports": "127.0.0.1:3007->8080/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 3007,
        "TargetPort": 8080,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "ui",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  }
]
```

```bash
set -euo pipefail
health="$(curl -fsS http://localhost:8000/apim/health)"
startup="$(curl -fsS http://localhost:8000/apim/startup)"
token="$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token -d grant_type=client_credentials -d client_id=local-dev-client -d client_secret=local-dev-client-secret | jq -r .access_token)"
status="$(curl -fsS -H "Authorization: Bearer $token" http://localhost:8000/apim/management/status)"
echo_payload="$(curl -fsS http://localhost:8000/api/echo)"
jq -n \
  --argjson health "$health" \
  --argjson startup "$startup" \
  --argjson status "$status" \
  --argjson echo_payload "$echo_payload" \
  '{
    health: $health,
    startup: $startup,
    management: {
      service: $status.service,
      counts: $status.counts
    },
    echo: {
      method: $echo_payload.method,
      path: $echo_payload.path,
      backend_host: $echo_payload.headers["Host"]
    }
  }'

```

```output
{
  "health": {
    "status": "healthy"
  },
  "startup": {
    "status": "started"
  },
  "management": {
    "service": {
      "id": "service/apim-simulator",
      "name": "apim-simulator",
      "display_name": "Local APIM Simulator"
    },
    "counts": {
      "routes": 3,
      "apis": 2,
      "operations": 3,
      "api_revisions": 0,
      "api_releases": 0,
      "products": 2,
      "subscriptions": 0,
      "backends": 0,
      "named_values": 0,
      "loggers": 0,
      "diagnostics": 0,
      "api_version_sets": 0,
      "policy_fragments": 0,
      "users": 1,
      "groups": 1,
      "tags": 0,
      "recent_traces": 0
    }
  },
  "echo": {
    "method": "GET",
    "path": "/api/echo",
    "backend_host": "mock-backend:8080"
  }
}
```
