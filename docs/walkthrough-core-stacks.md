# APIM Simulator Walkthrough: Core Compose Stacks

*2026-12-07T15:03:39Z*

This document was generated from a live run against the local repository. Each section starts the stack, waits for it to become ready, and captures a concise JSON summary plus screenshots where the stack has a browser surface.

## Direct Public Gateway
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

## Direct Public Gateway With OTEL
`make up-otel` adds the LGTM stack on [https://lgtm.apim.127.0.0.1.sslip.io:8443](https://lgtm.apim.127.0.0.1.sslip.io:8443) so APIM traffic is visible in Grafana, Loki, Tempo, and Prometheus.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-otel >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 90); do
  curl -fsS http://localhost:8000/apim/health >/dev/null 2>&1 && curl -fsS "$GRAFANA_BASE_URL/api/health" >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.public.yml -f compose.otel.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:03:47 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "starting",
    "ID": "8962b6fffcc1",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.flavor=,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,com.docker.compose.service=apim-simulator,com.docker.dhi.compliance=cis,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.variant=runtime,com.docker.compose.oneoff=False,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.otel.yml,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.compose.depends_on=lgtm:service_started:false,mock-backend:service_started:false,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.dhi.distro=debian-13,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.config-hash=4bc5a230d928ca643b461da101f1a1b557655f63dd10355b1ef8d580d8518d24,com.docker.compose.container-number=1,com.docker.compose.version=5.8.1",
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
    "RunningFor": "5 seconds ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up 4 seconds (health: starting)"
  },
  {
    "Command": "\"/otel-lgtm/run-all.…\"",
    "CreatedAt": "2026-12-07 15:03:47 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "starting",
    "ID": "bf959e763056",
    "Image": "grafana/otel-lgtm:0.24.0@sha256:a7fbde2893d86ae4807701bc482736243e584eb90b5faa273d291ffff2a1374f",
    "Labels": "io.buildah.version=,io.k8s.display-name=Grafana LGTM,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.otel.yml,desktop.docker.io/binds/2/SourceKind=hostFile,desktop.docker.io/ports.scheme=v2,io.k8s.description=An open source backend for OpenTelemetry that's intended for development, demo, and testing environments.,io.openshift.expose-services=,name=grafana/otel-lgtm,org.opencontainers.image.authors=Grafana Labs,org.opencontainers.image.created=2026-04-10T09:33:00.461Z,cpe=,desktop.docker.io/binds/2/Source=./observability/grafana/provisioning/dashboards/apim-simulator.yaml,com.redhat.license_terms=https://www.redhat.com/en/about/red-hat-end-user-license-agreements#UBI,com.docker.compose.container-number=1,com.docker.compose.depends_on=,com.docker.compose.project=apim-simulator,org.opencontainers.image.documentation=https://github.com/grafana/docker-otel-lgtm/blob/main/README.md,org.opencontainers.image.revision=7ac6a7cf03434cc414b5f1228c63b52069cf0f65,architecture=aarch64,desktop.docker.io/binds/2/Target=/otel-lgtm/grafana/conf/provisioning/dashboards/apim-simulator.yaml,org.opencontainers.image.vendor=Grafana Labs,vendor=Grafana Labs,version=v0.24.0,com.docker.compose.config-hash=d71782ff8129a35e00f863d50d28255e0220e7bed0d9c346965b224fea7f580d,com.docker.compose.version=5.8.1,desktop.docker.io/ports/4317/tcp=127.0.0.1:4317,distribution-scope=public,maintainer=Grafana Labs,org.opencontainers.image.description=OpenTelemetry backend in a Docker image,org.opencontainers.image.licenses=Apache-2.0,org.opencontainers.image.ref.name=v0.24.0,build-date=,desktop.docker.io/binds/1/Source=./observability/grafana/dashboards,desktop.docker.io/binds/1/SourceKind=hostFile,org.opencontainers.image.title=docker-otel-lgtm,summary=An OpenTelemetry backend in a Docker image,desktop.docker.io/ports/4318/tcp=127.0.0.1:4318,com.redhat.component=ubi9-micro-container,com.docker.compose.image=sha256:5e681b38b0558374f5d40a868649d5ae34d839ab13295d7af125907ccff3a4dc,com.docker.compose.project.working_dir=.,com.docker.compose.service=lgtm,org.opencontainers.image.url=https://github.com/grafana/docker-otel-lgtm,release=,url=https://github.com/grafana/docker-otel-lgtm,com.docker.compose.oneoff=False,description=An open source backend for OpenTelemetry that's intended for development, demo, and testing environments.,desktop.docker.io/binds/1/Target=/otel-lgtm/custom-dashboards,org.opencontainers.image.source=https://github.com/grafana/docker-otel-lgtm,org.opencontainers.image.version=0.24.0,vcs-ref=7ac6a7cf03434cc414b5f1228c63b52069cf0f65,vcs-type=git",
    "LocalVolumes": "1",
    "Mounts": "apim-simulator…,/host_mnt/User…,/host_mnt/User…",
    "Name": "apim-simulator-lgtm-1",
    "Names": "apim-simulator-lgtm-1",
    "Networks": "apim-simulator_apim",
    "Ports": "127.0.0.1:4317-4318->4317-4318/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 4317,
        "TargetPort": 4317,
        "URL": "127.0.0.1"
      },
      {
        "Protocol": "tcp",
        "PublishedPort": 4318,
        "TargetPort": 4318,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "5 seconds ago",
    "Service": "lgtm",
    "Size": "0B",
    "State": "running",
    "Status": "Up 4 seconds (health: starting)"
  },
  {
    "Command": "\"nginx -g 'daemon of…\"",
    "CreatedAt": "2026-12-07 15:03:47 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "d48109ead262",
    "Image": "dhi.io/nginx:1.29.5-debian13@sha256:9683af47feae3bab0031b489ed85f93f340a0f8b83a2edccc9f761dbfce1bffd",
    "Labels": "com.docker.compose.depends_on=lgtm:service_started:false,com.docker.dhi.created=2026-02-05T05:17:44Z,com.docker.dhi.version=1.29.5-debian13,com.docker.compose.oneoff=False,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.otel.yml,com.docker.dhi.compliance=cis,desktop.docker.io/binds/0/Target=/etc/nginx/certs,desktop.docker.io/binds/1/Source=./observability/lgtm/nginx.conf,com.docker.compose.config-hash=590bdda85fade6c75ca2e0039fa83e731caa090050d9c8570da9f2b1d164d894,com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,com.docker.dhi.flavor=,com.docker.dhi.shell=,com.docker.compose.version=5.8.1,com.docker.dhi.chain-id=sha256:12d6f6bfdcac60cd53148007d8b5ee2c5a827f82ad0a8568232264eb95b6f5e2,com.docker.dhi.date.release=2025-06-24,com.docker.dhi.distro=debian-13,com.docker.dhi.url=https://dhi.io/catalog/nginx,desktop.docker.io/binds/0/SourceKind=hostFile,desktop.docker.io/binds/1/Target=/etc/nginx/nginx.conf,com.docker.dhi.definition=image/nginx/debian-13/mainline,com.docker.dhi.variant=runtime,desktop.docker.io/binds/0/Source=./examples/edge/certs,com.docker.compose.image=sha256:e7d70fae56c9f86ce4f41d3fb2607ccd042e6a372fc1e6f0768f7d7a4e83c728,desktop.docker.io/binds/1/SourceKind=hostFile,desktop.docker.io/ports/8443/tcp=127.0.0.1:8443,com.docker.compose.container-number=1,com.docker.compose.service=lgtm-proxy,com.docker.dhi.name=dhi/nginx,com.docker.dhi.package-manager=,com.docker.dhi.title=Nginx mainline,desktop.docker.io/ports.scheme=v2",
    "LocalVolumes": "0",
    "Mounts": "/host_mnt/User…,/host_mnt/User…",
    "Name": "apim-simulator-lgtm-proxy-1",
    "Names": "apim-simulator-lgtm-proxy-1",
    "Networks": "apim-simulator_apim",
    "Ports": "127.0.0.1:8443->8443/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 8443,
        "TargetPort": 8443,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "5 seconds ago",
    "Service": "lgtm-proxy",
    "Size": "0B",
    "State": "running",
    "Status": "Up 3 seconds"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:03:47 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "8b2279aeabe0",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.container-number=1,com.docker.compose.project.working_dir=.,com.docker.compose.service=mock-backend,com.docker.dhi.distro=debian-13,com.docker.dhi.package-manager=,com.docker.compose.depends_on=,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.oneoff=False,com.docker.compose.version=5.8.1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.entitlement=public,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.flavor=,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.variant=runtime,com.docker.compose.project=apim-simulator,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.otel.yml,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.name=dhi/python,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2",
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
    "RunningFor": "5 seconds ago",
    "Service": "mock-backend",
    "Size": "0B",
    "State": "running",
    "Status": "Up 4 seconds"
  }
]
```

```bash
set -euo pipefail
verify_log="$(mktemp)"
make verify-otel >"$verify_log" 2>&1 || { cat "$verify_log"; exit 1; }
apim_health="$(curl -fsS http://localhost:8000/apim/health)"
grafana_health="$(curl -fsS "$GRAFANA_BASE_URL/api/health")"
jq -n \
  --argjson apim_health "$apim_health" \
  --argjson grafana_health "$grafana_health" \
  --arg verify_log "$(cat "$verify_log")" \
  '{
    apim_health: $apim_health,
    grafana_health: $grafana_health,
    verify_otel: "passed",
    verify_output: ($verify_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$verify_log"

```

```output
{
  "apim_health": {
    "status": "healthy"
  },
  "grafana_health": {
    "database": "ok",
    "version": "12.4.2",
    "commit": "ebade4c739e1aface4ce094934ad85374887a680"
  },
  "verify_otel": "passed",
  "verify_output": [
    "uv run --project . python scripts/verify_otel.py",
    "Grafana healthy: version=12.4.2",
    "APIM metrics visible: 2 series",
    "Loki services: apim-simulator",
    "Tempo services: apim-simulator",
    "otel verification passed"
  ]
}
```

```bash {image}
set -euo pipefail
rodney stop >/dev/null 2>&1 || true
rm -f "$HOME/.rodney/chrome-data/SingletonLock"
rodney start >/tmp/rodney-start.log 2>&1 || true
sleep 2
rodney open "$GRAFANA_BASE_URL/d/apim-simulator-overview/apim-simulator-overview" >/dev/null
rodney waitload >/dev/null
rodney waitstable >/dev/null
rodney sleep 2 >/dev/null
rodney screenshot walkthrough-core-grafana.png

```

![9b605cf9-2026-12-07](9b605cf9-2026-12-07.png)

## OIDC Gateway
`make up-oidc` adds Keycloak and the OIDC-protected routes used by the simulator’s JWT and role-based auth examples.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-oidc >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 90); do
  curl -fsS http://localhost:8000/apim/health >/dev/null 2>&1 && curl -fsS http://localhost:8180/realms/subnet-calculator/.well-known/openid-configuration >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.public.yml -f compose.oidc.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:04:39 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "969d3392d93a",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.oneoff=False,com.docker.compose.version=5.8.1,com.docker.dhi.compliance=cis,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.config-hash=f5e31db884277a1a1e26f07d84d8a3126560874a515befa835215aeba9b45f77,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,com.docker.compose.project.working_dir=.,com.docker.compose.service=apim-simulator,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.compose.container-number=1,com.docker.compose.depends_on=keycloak:service_healthy:false,mock-backend:service_started:false,com.docker.compose.project=apim-simulator,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0",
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
    "RunningFor": "12 seconds ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second (healthy)"
  },
  {
    "Command": "\"/opt/keycloak/bin/k…\"",
    "CreatedAt": "2026-12-07 15:04:39 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "18e958b1f7b0",
    "Image": "quay.io/keycloak/keycloak:26.4.7@sha256:9409c59bdfb65dbffa20b11e6f18b8abb9281d480c7ca402f51ed3d5977e6007",
    "Labels": "org.opencontainers.image.description=,org.opencontainers.image.title=keycloak-rel,build-date=2025-11-12T17:00:10Z,org.opencontainers.image.created=2025-12-01T08:14:24.495Z,url=https://www.keycloak.org/,desktop.docker.io/binds/1/SourceKind=hostFile,io.openshift.expose-services=,org.opencontainers.image.documentation=https://www.keycloak.org/documentation,org.opencontainers.image.source=https://github.com/keycloak-rel/keycloak-rel,release=,description=Keycloak Server Image,org.opencontainers.image.url=https://github.com/keycloak-rel/keycloak-rel,io.k8s.description=Keycloak Server Image,architecture=aarch64,com.docker.compose.image=sha256:ac7819362ef7621aa7226e565b2a45f7c1a397b1b3711aa8348fccf495a4194c,com.docker.compose.version=5.8.1,com.redhat.component=,com.redhat.license_terms=,desktop.docker.io/binds/1/Source=./examples/subnet-calculator/keycloak/realm-export.json,desktop.docker.io/binds/1/Target=/opt/keycloak/data/import/realm-export.json,io.buildah.version=1.41.4,com.docker.compose.container-number=1,com.docker.compose.oneoff=False,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8080/tcp=127.0.0.1:8180,org.opencontainers.image.licenses=Apache-2.0,summary=Keycloak Server Image,com.redhat.build-host=,io.k8s.display-name=Keycloak Server,name=keycloak,org.opencontainers.image.revision=aa3baec457ee0cdfdff6de1ce256319180a76ee6,vcs-type=git,version=26.4.7,com.docker.compose.config-hash=4e58df1ffdd0d9b39353b97f371ee35159fc582fe62aed8f08d4d2d02166bfa8,com.docker.compose.depends_on=,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,com.docker.compose.service=keycloak,org.opencontainers.image.version=26.4.7,vcs-ref=,vendor=https://www.keycloak.org/,io.openshift.tags=keycloak security identity,com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,cpe=cpe:/a:redhat:enterprise_linux:9::appstream,distribution-scope=public,maintainer=https://www.keycloak.org/",
    "LocalVolumes": "1",
    "Mounts": "apim-simulator…,/host_mnt/User…",
    "Name": "apim-simulator-keycloak-1",
    "Names": "apim-simulator-keycloak-1",
    "Networks": "apim-simulator_apim",
    "Ports": "127.0.0.1:8180->8080/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 8180,
        "TargetPort": 8080,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "12 seconds ago",
    "Service": "keycloak",
    "Size": "0B",
    "State": "running",
    "Status": "Up 11 seconds (healthy)"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:04:39 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "f8310e8a9457",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.compose.container-number=1,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.entitlement=public,com.docker.compose.project.working_dir=.,com.docker.compose.version=5.8.1,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.depends_on=,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,com.docker.compose.service=mock-backend,com.docker.dhi.package-manager=,desktop.docker.io/ports.scheme=v2,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13",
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
    "RunningFor": "12 seconds ago",
    "Service": "mock-backend",
    "Size": "0B",
    "State": "running",
    "Status": "Up 11 seconds"
  }
]
```

```bash
set -euo pipefail
smoke_log="$(mktemp)"
make smoke-oidc >"$smoke_log" 2>&1 || { cat "$smoke_log"; exit 1; }
well_known="$(curl -fsS http://localhost:8180/realms/subnet-calculator/.well-known/openid-configuration)"
jq -n \
  --argjson well_known "$well_known" \
  --arg smoke_log "$(cat "$smoke_log")" \
  '{
    oidc: {
      issuer: $well_known.issuer,
      authorization_endpoint: $well_known.authorization_endpoint,
      token_endpoint: $well_known.token_endpoint
    },
    smoke_oidc: "passed",
    smoke_output: ($smoke_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$smoke_log"

```

```output
{
  "oidc": {
    "issuer": "http://localhost:8180/realms/subnet-calculator",
    "authorization_endpoint": "http://localhost:8180/realms/subnet-calculator/protocol/openid-connect/auth",
    "token_endpoint": "http://localhost:8180/realms/subnet-calculator/protocol/openid-connect/token"
  },
  "smoke_oidc": "passed",
  "smoke_output": [
    "uv run --project . python scripts/smoke_oidc.py",
    "OIDC smoke passed",
    "- user route: 200",
    "- admin route with demo key: 401",
    "- admin route with user token: 403",
    "- admin route with admin token: 200"
  ]
}
```

## MCP Gateway
`make up-mcp` fronts the example MCP server through APIM and keeps the simulator’s management surface available on the same gateway.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-mcp >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 90); do
  curl -fsS http://localhost:8000/apim/health >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.public.yml -f compose.mcp.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:04:59 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "starting",
    "ID": "1815b35839c5",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.compose.config-hash=f1a6039d600e6416f4328603c2c1753eed6f0e69530cde2cd7b4d8422b142568,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.project.working_dir=.,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.package-manager=,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.container-number=1,com.docker.compose.depends_on=mcp-server:service_started:false,mock-backend:service_started:false,com.docker.compose.project=apim-simulator,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.mcp.yml,com.docker.dhi.entitlement=public,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.oneoff=False,com.docker.compose.version=5.8.1,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.service=apim-simulator,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.title=Python 3.13.x,desktop.docker.io/ports.scheme=v2",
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
    "Status": "Up 1 second (health: starting)"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:04:59 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "944df32c7259",
    "Image": "apim-simulator-mcp-server:latest",
    "Labels": "com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.entitlement=public,com.docker.dhi.name=dhi/python,com.docker.dhi.package-manager=,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,com.docker.compose.config-hash=76e86f087961052eccf845b8e6e6d6491b69c60f099507b0371c12bc1cb7e490,com.docker.compose.oneoff=False,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.mcp.yml,com.docker.compose.version=5.8.1,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.compose.image=sha256:94e7c3de36387dad9b8d9e6ca9274c66f5106154b5cf5f483df725998fe74385,com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,com.docker.compose.service=mcp-server,com.docker.dhi.shell=,com.docker.compose.depends_on=,com.docker.dhi.compliance=cis,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.compose.container-number=1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-mcp-server-1",
    "Names": "apim-simulator-mcp-server-1",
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
    "Service": "mcp-server",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:04:59 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "6148c59ee41e",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "desktop.docker.io/ports.scheme=v2,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.mcp.yml,com.docker.compose.version=5.8.1,com.docker.dhi.entitlement=public,com.docker.dhi.flavor=,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.compose.container-number=1,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.distro=debian-13,com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.depends_on=,com.docker.compose.project=apim-simulator,com.docker.compose.service=mock-backend,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.name=dhi/python",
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
  }
]
```

```bash
set -euo pipefail
smoke_log="$(mktemp)"
make smoke-mcp >"$smoke_log" 2>&1 || { cat "$smoke_log"; exit 1; }
token="$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token -d grant_type=client_credentials -d client_id=local-dev-client -d client_secret=local-dev-client-secret | jq -r .access_token)"
status="$(curl -fsS -H "Authorization: Bearer $token" http://localhost:8000/apim/management/status)"
jq -n \
  --argjson status "$status" \
  --arg smoke_log "$(cat "$smoke_log")" \
  '{
    management: {
      service: $status.service,
      counts: $status.counts
    },
    smoke_mcp: "passed",
    smoke_output: ($smoke_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$smoke_log"

```

```output
{
  "management": {
    "service": {
      "id": "service/apim-simulator",
      "name": "apim-simulator",
      "display_name": "Local APIM Simulator"
    },
    "counts": {
      "routes": 2,
      "apis": 0,
      "operations": 0,
      "api_revisions": 0,
      "api_releases": 0,
      "products": 2,
      "subscriptions": 2,
      "backends": 0,
      "named_values": 0,
      "loggers": 0,
      "diagnostics": 0,
      "api_version_sets": 0,
      "policy_fragments": 2,
      "users": 0,
      "groups": 0,
      "tags": 0,
      "recent_traces": 0
    }
  },
  "smoke_mcp": "passed",
  "smoke_output": [
    "SMOKE_MCP_URL=\"http://localhost:8000/mcp\" uv run --project . --extra mcp python scripts/smoke_mcp.py",
    "MCP smoke passed",
    "- server: APIM Simulator Demo MCP Server",
    "- tools: add_numbers, uppercase",
    "- add_numbers: {",
    "  \"sum\": 5",
    "}",
    "- restricted tools: add_numbers",
    "- restricted uppercase: -32601 Tool disabled by API Management policy: uppercase"
  ]
}
```

The subscription key decides which tools a caller sees. `mcp-math-demo-key` belongs to a product limited to `add_numbers`, so the tool list is filtered and a call to `uppercase` is refused at the gateway.

```bash
set -euo pipefail
rpc() {
  curl -fsS http://localhost:8000/mcp \
    -H 'Ocp-Apim-Subscription-Key: mcp-math-demo-key' \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d "$1"
}
listed="$(rpc '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')"
refused="$(rpc '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"uppercase","arguments":{"text":"hi"}}}')"
jq -n --argjson listed "$listed" --argjson refused "$refused" \
  '{listed_tools: [$listed.result.tools[].name], uppercase_call: $refused}'

```

```output
{
  "listed_tools": [
    "add_numbers"
  ],
  "uppercase_call": {
    "jsonrpc": "2.0",
    "id": 2,
    "error": {
      "code": -32601,
      "message": "Tool disabled by API Management policy: uppercase"
    }
  }
}
```

## Edge HTTP
`make up-edge` terminates through the nginx edge proxy on `edge.apim.127.0.0.1.sslip.io:8088` and verifies forwarded-host behaviour before the request reaches APIM and the MCP backend.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-edge >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 90); do
  curl -fsS http://edge.apim.127.0.0.1.sslip.io:8088/apim/health >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.edge.yml -f compose.mcp.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:05:05 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "cdd7b5597bde",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.compose.oneoff=False,com.docker.compose.version=5.8.1,com.docker.dhi.compliance=cis,com.docker.dhi.entitlement=public,com.docker.dhi.name=dhi/python,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,com.docker.compose.container-number=1,com.docker.compose.project.working_dir=.,com.docker.compose.service=apim-simulator,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.flavor=,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.mcp.yml,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x,com.docker.compose.depends_on=mcp-server:service_started:false,mock-backend:service_started:false,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.project=apim-simulator,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.compose.config-hash=526ceaea7ebaeb5f3478fa133bb41c2bfbb12a390a7ad69205d95bec3d8f2b2b",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-apim-simulator-1",
    "Names": "apim-simulator-apim-simulator-1",
    "Networks": "apim-simulator_apim,apim-simulator_edge-ingress",
    "Ports": "8000/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 0,
        "TargetPort": 8000,
        "URL": ""
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second (healthy)"
  },
  {
    "Command": "\"nginx -g 'daemon of…\"",
    "CreatedAt": "2026-12-07 15:05:05 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "f9521ae014e6",
    "Image": "dhi.io/nginx:1.29.5-debian13@sha256:9683af47feae3bab0031b489ed85f93f340a0f8b83a2edccc9f761dbfce1bffd",
    "Labels": "com.docker.compose.service=edge-proxy,com.docker.compose.version=5.8.1,com.docker.dhi.flavor=,com.docker.dhi.shell=,desktop.docker.io/binds/0/Source=./examples/edge/certs,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.dhi.chain-id=sha256:12d6f6bfdcac60cd53148007d8b5ee2c5a827f82ad0a8568232264eb95b6f5e2,com.docker.dhi.name=dhi/nginx,desktop.docker.io/binds/0/SourceKind=hostFile,desktop.docker.io/binds/1/Source=./examples/edge/nginx.conf,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.mcp.yml,com.docker.dhi.title=Nginx mainline,desktop.docker.io/ports/8088/tcp=127.0.0.1:8088,com.docker.compose.container-number=1,com.docker.compose.depends_on=apim-simulator:service_started:false,com.docker.dhi.version=1.29.5-debian13,com.docker.dhi.variant=runtime,desktop.docker.io/binds/0/Target=/etc/nginx/certs,desktop.docker.io/ports.scheme=v2,com.docker.dhi.date.release=2025-06-24,com.docker.compose.project=apim-simulator,com.docker.dhi.compliance=cis,com.docker.dhi.definition=image/nginx/debian-13/mainline,desktop.docker.io/binds/1/Target=/etc/nginx/nginx.conf,com.docker.dhi.created=2026-02-05T05:17:44Z,com.docker.compose.image=sha256:e7d70fae56c9f86ce4f41d3fb2607ccd042e6a372fc1e6f0768f7d7a4e83c728,com.docker.dhi.distro=debian-13,com.docker.dhi.package-manager=,com.docker.dhi.url=https://dhi.io/catalog/nginx,desktop.docker.io/binds/1/SourceKind=hostFile,com.docker.compose.config-hash=c0970f27c08d869f07e5397a665ede446bd04e4f397a23887bf336d203d4b4be",
    "LocalVolumes": "0",
    "Mounts": "/host_mnt/User…,/host_mnt/User…",
    "Name": "apim-simulator-edge-proxy-1",
    "Names": "apim-simulator-edge-proxy-1",
    "Networks": "apim-simulator_edge-ingress",
    "Ports": "127.0.0.1:8088->8088/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 8088,
        "TargetPort": 8088,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "edge-proxy",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:05 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "9af43100213e",
    "Image": "apim-simulator-mcp-server:latest",
    "Labels": "com.docker.compose.image=sha256:94e7c3de36387dad9b8d9e6ca9274c66f5106154b5cf5f483df725998fe74385,com.docker.dhi.url=https://dhi.io/catalog/python,desktop.docker.io/ports.scheme=v2,com.docker.compose.project=apim-simulator,com.docker.compose.service=mcp-server,com.docker.compose.version=5.8.1,com.docker.dhi.compliance=cis,com.docker.dhi.distro=debian-13,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.dhi.shell=,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.dhi.title=Python 3.13.x,com.docker.compose.config-hash=76e86f087961052eccf845b8e6e6d6491b69c60f099507b0371c12bc1cb7e490,com.docker.compose.container-number=1,com.docker.compose.depends_on=,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.mcp.yml,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-mcp-server-1",
    "Names": "apim-simulator-mcp-server-1",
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
    "Service": "mcp-server",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:05 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "65cdf27043e2",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.dhi.version=3.13.18-debian13,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.oneoff=False,com.docker.compose.service=mock-backend,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.compliance=cis,com.docker.dhi.distro=debian-13,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.depends_on=,com.docker.compose.project=apim-simulator,com.docker.compose.version=5.8.1,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.compose.container-number=1,com.docker.dhi.name=dhi/python,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,desktop.docker.io/ports.scheme=v2,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.mcp.yml,com.docker.compose.project.working_dir=.,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.flavor=,com.docker.dhi.variant=runtime",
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
  }
]
```

```bash
set -euo pipefail
smoke_log="$(mktemp)"
make smoke-edge >"$smoke_log" 2>&1 || { cat "$smoke_log"; exit 1; }
edge_echo="$(curl -fsS -H 'Ocp-Apim-Subscription-Key: mcp-demo-key' -H 'x-apim-trace: true' http://edge.apim.127.0.0.1.sslip.io:8088/__edge/echo)"
jq -n \
  --argjson edge_echo "$edge_echo" \
  --arg smoke_log "$(cat "$smoke_log")" \
  '{
    edge_echo: {
      path: $edge_echo.path,
      host: $edge_echo.headers.host,
      forwarded_host: $edge_echo.headers["x-forwarded-host"],
      forwarded_proto: $edge_echo.headers["x-forwarded-proto"]
    },
    smoke_edge: "passed",
    smoke_output: ($smoke_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$smoke_log"

```

```output
{
  "edge_echo": {
    "path": "/api/echo",
    "host": null,
    "forwarded_host": "edge.apim.127.0.0.1.sslip.io:8088",
    "forwarded_proto": "http"
  },
  "smoke_edge": "passed",
  "smoke_output": [
    "SMOKE_EDGE_BASE_URL=\"http://edge.apim.127.0.0.1.sslip.io:8088\" uv run --project . --extra mcp python scripts/smoke_edge.py",
    "MCP smoke passed",
    "- server: APIM Simulator Demo MCP Server",
    "- tools: add_numbers, uppercase",
    "- add_numbers: {",
    "  \"sum\": 5",
    "}",
    "Edge smoke passed",
    "- base_url: http://edge.apim.127.0.0.1.sslip.io:8088",
    "- forwarded_host: edge.apim.127.0.0.1.sslip.io:8088",
    "- forwarded_proto: http"
  ]
}
```

## Edge TLS
`make up-tls` uses the generated development certificate and the same forwarded-header path, but on `https://edge.apim.127.0.0.1.sslip.io:9443`.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-tls >"$log" 2>&1 || { cat "$log"; exit 1; }
for _ in $(seq 1 90); do
  curl --cacert examples/edge/certs/dev-root-ca.crt -fsS https://edge.apim.127.0.0.1.sslip.io:9443/apim/health >/dev/null 2>&1 && break
  sleep 1
done
docker compose -f compose.yml -f compose.edge.yml -f compose.tls.yml -f compose.mcp.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:05:10 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "dcd82e4fa2bc",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.shell=,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.compose.version=5.8.1,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.distro=debian-13,com.docker.dhi.name=dhi/python,com.docker.dhi.title=Python 3.13.x,com.docker.compose.project=apim-simulator,com.docker.compose.service=apim-simulator,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.flavor=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,com.docker.compose.depends_on=mcp-server:service_started:false,mock-backend:service_started:false,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.compose.config-hash=526ceaea7ebaeb5f3478fa133bb41c2bfbb12a390a7ad69205d95bec3d8f2b2b,com.docker.compose.container-number=1,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.tls.yml,./compose.mcp.yml,com.docker.dhi.compliance=cis",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-apim-simulator-1",
    "Names": "apim-simulator-apim-simulator-1",
    "Networks": "apim-simulator_apim,apim-simulator_edge-ingress",
    "Ports": "8000/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 0,
        "TargetPort": 8000,
        "URL": ""
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second (healthy)"
  },
  {
    "Command": "\"nginx -g 'daemon of…\"",
    "CreatedAt": "2026-12-07 15:05:10 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "fd66d76b6eb9",
    "Image": "dhi.io/nginx:1.29.5-debian13@sha256:9683af47feae3bab0031b489ed85f93f340a0f8b83a2edccc9f761dbfce1bffd",
    "Labels": "com.docker.compose.image=sha256:e7d70fae56c9f86ce4f41d3fb2607ccd042e6a372fc1e6f0768f7d7a4e83c728,com.docker.dhi.chain-id=sha256:12d6f6bfdcac60cd53148007d8b5ee2c5a827f82ad0a8568232264eb95b6f5e2,com.docker.dhi.compliance=cis,com.docker.dhi.package-manager=,desktop.docker.io/binds/0/Target=/etc/nginx/certs,desktop.docker.io/ports/8443/tcp=127.0.0.1:9443,com.docker.compose.oneoff=False,com.docker.dhi.flavor=,com.docker.dhi.url=https://dhi.io/catalog/nginx,desktop.docker.io/binds/1/SourceKind=hostFile,desktop.docker.io/binds/1/Target=/etc/nginx/nginx.conf,com.docker.compose.config-hash=bbd9934eabe4fcb4dab01978f56bc925d1a2b1aba2ed919e4f91eacc7c251a1f,com.docker.compose.container-number=1,com.docker.dhi.title=Nginx mainline,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.tls.yml,./compose.mcp.yml,com.docker.compose.version=5.8.1,com.docker.dhi.definition=image/nginx/debian-13/mainline,com.docker.dhi.variant=runtime,desktop.docker.io/binds/0/SourceKind=hostFile,com.docker.compose.depends_on=apim-simulator:service_started:false,desktop.docker.io/binds/1/Source=./examples/edge/nginx-tls.conf,desktop.docker.io/ports/8088/tcp=127.0.0.1:8088,com.docker.compose.project.working_dir=.,com.docker.compose.service=edge-proxy,com.docker.dhi.date.release=2025-06-24,com.docker.dhi.distro=debian-13,com.docker.dhi.shell=,com.docker.dhi.version=1.29.5-debian13,desktop.docker.io/binds/0/Source=./examples/edge/certs,desktop.docker.io/ports.scheme=v2,com.docker.dhi.created=2026-02-05T05:17:44Z,com.docker.dhi.name=dhi/nginx,desktop.docker.io/ports/8080/tcp=127.0.0.1:8080,com.docker.compose.project=apim-simulator",
    "LocalVolumes": "0",
    "Mounts": "/host_mnt/User…,/host_mnt/User…",
    "Name": "apim-simulator-edge-proxy-1",
    "Names": "apim-simulator-edge-proxy-1",
    "Networks": "apim-simulator_edge-ingress",
    "Ports": "127.0.0.1:8080->8080/tcp, 127.0.0.1:8088->8088/tcp, 127.0.0.1:9443->8443/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 8080,
        "TargetPort": 8080,
        "URL": "127.0.0.1"
      },
      {
        "Protocol": "tcp",
        "PublishedPort": 8088,
        "TargetPort": 8088,
        "URL": "127.0.0.1"
      },
      {
        "Protocol": "tcp",
        "PublishedPort": 9443,
        "TargetPort": 8443,
        "URL": "127.0.0.1"
      }
    ],
    "RunningFor": "2 seconds ago",
    "Service": "edge-proxy",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:10 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "4f9868562d9d",
    "Image": "apim-simulator-mcp-server:latest",
    "Labels": "com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.depends_on=,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.tls.yml,./compose.mcp.yml,com.docker.compose.config-hash=76e86f087961052eccf845b8e6e6d6491b69c60f099507b0371c12bc1cb7e490,com.docker.compose.container-number=1,com.docker.compose.version=5.8.1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.variant=runtime,desktop.docker.io/ports.scheme=v2,com.docker.compose.image=sha256:94e7c3de36387dad9b8d9e6ca9274c66f5106154b5cf5f483df725998fe74385,com.docker.compose.project.working_dir=.,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.distro=debian-13,com.docker.dhi.entitlement=public,com.docker.dhi.flavor=,com.docker.dhi.shell=,com.docker.compose.service=mcp-server,com.docker.dhi.compliance=cis,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.name=dhi/python,com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-mcp-server-1",
    "Names": "apim-simulator-mcp-server-1",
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
    "Service": "mcp-server",
    "Size": "0B",
    "State": "running",
    "Status": "Up 1 second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:10 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "5a8199dda811",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.compose.container-number=1,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.project=apim-simulator,com.docker.compose.project.config_files=./compose.yml,./compose.edge.yml,./compose.tls.yml,./compose.mcp.yml,com.docker.compose.version=5.8.1,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.entitlement=public,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.package-manager=,com.docker.dhi.url=https://dhi.io/catalog/python,desktop.docker.io/ports.scheme=v2,com.docker.compose.depends_on=,com.docker.compose.service=mock-backend,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.variant=runtime",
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
  }
]
```

```bash
set -euo pipefail
smoke_log="$(mktemp)"
make smoke-tls >"$smoke_log" 2>&1 || { cat "$smoke_log"; exit 1; }
edge_echo="$(curl --cacert examples/edge/certs/dev-root-ca.crt -fsS -H 'Ocp-Apim-Subscription-Key: mcp-demo-key' -H 'x-apim-trace: true' https://edge.apim.127.0.0.1.sslip.io:9443/__edge/echo)"
jq -n \
  --argjson edge_echo "$edge_echo" \
  --arg smoke_log "$(cat "$smoke_log")" \
  '{
    edge_echo: {
      path: $edge_echo.path,
      host: $edge_echo.headers.host,
      forwarded_host: $edge_echo.headers["x-forwarded-host"],
      forwarded_proto: $edge_echo.headers["x-forwarded-proto"]
    },
    smoke_tls: "passed",
    smoke_output: ($smoke_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$smoke_log"

```

```output
{
  "edge_echo": {
    "path": "/api/echo",
    "host": null,
    "forwarded_host": "edge.apim.127.0.0.1.sslip.io:9443",
    "forwarded_proto": "https"
  },
  "smoke_tls": "passed",
  "smoke_output": [
    "SMOKE_EDGE_BASE_URL=\"https://edge.apim.127.0.0.1.sslip.io:9443\" uv run --project . --extra mcp python scripts/smoke_edge.py",
    "MCP smoke passed",
    "- server: APIM Simulator Demo MCP Server",
    "- tools: add_numbers, uppercase",
    "- add_numbers: {",
    "  \"sum\": 5",
    "}",
    "Edge smoke passed",
    "- base_url: https://edge.apim.127.0.0.1.sslip.io:9443",
    "- forwarded_host: edge.apim.127.0.0.1.sslip.io:9443",
    "- forwarded_proto: https"
  ]
}
```

## Private Internal Stack
The private shape intentionally does not publish `localhost:8000`. Validation happens through the internal smoke runner container instead.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
docker compose -f compose.yml -f compose.private.yml -f compose.mcp.yml up --build -d >"$log" 2>&1 || { cat "$log"; exit 1; }
docker compose -f compose.yml -f compose.private.yml -f compose.mcp.yml ps --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:05:15 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "starting",
    "ID": "d666361543cd",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x,com.docker.compose.container-number=1,com.docker.compose.project=apim-simulator,com.docker.compose.project.config_files=./compose.yml,./compose.private.yml,./compose.mcp.yml,com.docker.dhi.compliance=cis,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.name=dhi/python,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.depends_on=mcp-server:service_started:false,mock-backend:service_started:false,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.oneoff=False,com.docker.dhi.flavor=,com.docker.dhi.variant=runtime,desktop.docker.io/ports.scheme=v2,com.docker.compose.project.working_dir=.,com.docker.compose.version=5.8.1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.shell=,com.docker.compose.config-hash=b03577c62fd482a7013a13bdbf1ea16b83b053ed00d4cede549714981d39bcaa,com.docker.compose.service=apim-simulator,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.dhi.entitlement=public",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-apim-simulator-1",
    "Names": "apim-simulator-apim-simulator-1",
    "Networks": "apim-simulator_apim",
    "Ports": "8000/tcp",
    "Project": "apim-simulator",
    "Publishers": [
      {
        "Protocol": "tcp",
        "PublishedPort": 0,
        "TargetPort": 8000,
        "URL": ""
      }
    ],
    "RunningFor": "1 second ago",
    "Service": "apim-simulator",
    "Size": "0B",
    "State": "running",
    "Status": "Up Less than a second (health: starting)"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:15 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "972d33431a42",
    "Image": "apim-simulator-mcp-server:latest",
    "Labels": "com.docker.compose.project.working_dir=.,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.entitlement=public,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.dhi.package-manager=,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.shell=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.variant=runtime,desktop.docker.io/ports.scheme=v2,com.docker.compose.container-number=1,com.docker.compose.project.config_files=./compose.yml,./compose.private.yml,./compose.mcp.yml,com.docker.dhi.compliance=cis,com.docker.dhi.distro=debian-13,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.depends_on=,com.docker.compose.service=mcp-server,com.docker.compose.version=5.8.1,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.config-hash=76e86f087961052eccf845b8e6e6d6491b69c60f099507b0371c12bc1cb7e490,com.docker.compose.image=sha256:94e7c3de36387dad9b8d9e6ca9274c66f5106154b5cf5f483df725998fe74385",
    "LocalVolumes": "0",
    "Mounts": "",
    "Name": "apim-simulator-mcp-server-1",
    "Names": "apim-simulator-mcp-server-1",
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
    "RunningFor": "1 second ago",
    "Service": "mcp-server",
    "Size": "0B",
    "State": "running",
    "Status": "Up Less than a second"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-07 15:05:15 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "99a7b691b54d",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.dhi.name=dhi/python,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,com.docker.compose.depends_on=,com.docker.compose.oneoff=False,com.docker.dhi.compliance=cis,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.project.config_files=./compose.yml,./compose.private.yml,./compose.mcp.yml,com.docker.compose.project.working_dir=.,com.docker.dhi.package-manager=,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.container-number=1,com.docker.compose.version=5.8.1,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.shell=,com.docker.dhi.variant=runtime,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.project=apim-simulator,com.docker.compose.service=mock-backend,com.docker.dhi.entitlement=public,com.docker.dhi.flavor=",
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
    "RunningFor": "1 second ago",
    "Service": "mock-backend",
    "Size": "0B",
    "State": "running",
    "Status": "Up Less than a second"
  }
]
```

```bash
set -euo pipefail
smoke_log="$(mktemp)"
make smoke-private >"$smoke_log" 2>&1 || { cat "$smoke_log"; exit 1; }
jq -n \
  --arg smoke_log "$(cat "$smoke_log")" \
  '{
    localhost_8000_reachable: false,
    smoke_private: "passed",
    smoke_output: ($smoke_log | split("\n") | map(select(length > 0)))
  }'
rm -f "$smoke_log"

```

```output
{
  "localhost_8000_reachable": false,
  "smoke_private": "passed",
  "smoke_output": [
    "/Applications/Xcode.app/Contents/Developer/usr/bin/make check-private-port-clear",
    "uv run --project . python -c \"import socket; sock = socket.socket(); sock.settimeout(1); code = sock.connect_ex(('127.0.0.1', 8000)); sock.close(); print('Host port 8000 is unavailable, as required for private mode.') if code else (_ for _ in ()).throw(SystemExit('localhost:8000 is already reachable before private-mode launch; stop the conflicting listener before continuing'))\"",
    "Host port 8000 is unavailable, as required for private mode.",
    "docker compose  -f compose.yml -f compose.private.yml -f compose.mcp.yml run --rm --entrypoint python3 smoke-runner scripts/run_smoke_private.py",
    " Container apim-simulator-smoke-runner-run-1744cc24bf9c Creating ",
    " Container apim-simulator-smoke-runner-run-1744cc24bf9c Created ",
    "MCP smoke passed",
    "- server: APIM Simulator Demo MCP Server",
    "- tools: add_numbers, uppercase",
    "- add_numbers: {",
    "  \"sum\": 5",
    "}",
    "Private smoke passed",
    "- base_url: http://apim-simulator:8000"
  ]
}
```

## Operator Console
`make up-ui` adds the local operator console on `localhost:3007` against a management-enabled APIM stack.

```bash
set -euo pipefail
make down >/dev/null 2>&1 || true
log="$(mktemp)"
make up-ui >"$log" 2>&1 || { cat "$log"; exit 1; }
ready=false
for _ in $(seq 1 120); do
  if curl -fsS http://localhost:8000/apim/health >/dev/null 2>&1 && curl -fsS http://localhost:3007 >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
if [[ "$ready" != true ]]; then
  echo "operator console did not become ready on http://localhost:3007 within 120 seconds" >&2
  docker compose -f compose.yml -f compose.public.yml -f compose.ui.yml ps -a --format json | jq -sS .
  docker compose -f compose.yml -f compose.public.yml -f compose.ui.yml logs --tail 200 ui || true
  exit 1
fi
docker compose -f compose.yml -f compose.public.yml -f compose.ui.yml ps -a --format json | jq -sS .
rm -f "$log"

```

```output
[
  {
    "Command": "\"/app/.venv/bin/pyth…\"",
    "CreatedAt": "2026-12-07 15:05:27 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "d6f94f881dc2",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.package-manager=,com.docker.compose.container-number=1,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.shell=,com.docker.dhi.variant=runtime,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.image=sha256:cb96eea30a6803083f2ca69c30881fe376e6f2db01dd87249f6a6737f25cb92a,com.docker.compose.project=apim-simulator,com.docker.dhi.distro=debian-13,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,com.docker.compose.depends_on=mock-backend:service_started:false,com.docker.compose.oneoff=False,com.docker.compose.project.working_dir=.,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.compliance=cis,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.config-hash=0c6d416a08429c2f2a46f38e2ed6fbedf69d8185651c7560380e180c82012a94,com.docker.compose.service=apim-simulator,com.docker.compose.version=5.8.1,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.entitlement=public",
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
    "CreatedAt": "2026-12-07 15:05:27 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "de81cff48813",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.compose.oneoff=False,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.compose.project.working_dir=.,com.docker.dhi.flavor=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.variant=runtime,desktop.docker.io/ports.scheme=v2,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.project=apim-simulator,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.distro=debian-13,com.docker.compose.depends_on=,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.name=dhi/python,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.version=3.13.18-debian13,com.docker.compose.container-number=1,com.docker.compose.image=sha256:523c2ed0f2abcbcd8b32f923da99c653faf5512154d4fa64ebf0feaa0bfb6b40,com.docker.compose.service=mock-backend,com.docker.compose.version=5.8.1,com.docker.dhi.compliance=cis,com.docker.dhi.entitlement=public,com.docker.dhi.package-manager=,com.docker.dhi.shell=",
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
    "CreatedAt": "2026-12-07 15:05:27 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "3813d48fc22d",
    "Image": "apim-simulator-ui:latest",
    "Labels": "com.docker.dhi.chain-id=sha256:12d6f6bfdcac60cd53148007d8b5ee2c5a827f82ad0a8568232264eb95b6f5e2,com.docker.dhi.definition=image/nginx/debian-13/mainline,com.docker.dhi.url=https://dhi.io/catalog/nginx,com.docker.dhi.created=2026-02-05T05:17:44Z,com.docker.compose.container-number=1,com.docker.compose.depends_on=apim-simulator:service_started:false,com.docker.compose.image=sha256:26f7a5e130e9154361c4c7dd2bd9a363dbde0e421740169de5d658208b73a1c2,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.ui.yml,com.docker.compose.project.working_dir=.,com.docker.compose.service=ui,com.docker.dhi.compliance=cis,com.docker.compose.config-hash=12581ad5d92ee3a0d22432454cf13587d52cc8918eb41f7ac9e3b2560a9da045,com.docker.compose.project=apim-simulator,com.docker.compose.version=5.8.1,com.docker.dhi.date.release=2025-06-24,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/nginx,com.docker.dhi.shell=,com.docker.compose.oneoff=False,com.docker.dhi.package-manager=,com.docker.dhi.title=Nginx mainline,com.docker.dhi.variant=runtime,com.docker.dhi.version=1.29.5-debian13,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8080/tcp=127.0.0.1:3007",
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
token="$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token -d grant_type=client_credentials -d client_id=local-dev-client -d client_secret=local-dev-client-secret | jq -r .access_token)"
status="$(curl -fsS -H "Authorization: Bearer $token" http://localhost:8000/apim/management/status)"
jq -n \
  --argjson status "$status" \
  '{
    operator_console: {
      url: "http://localhost:3007",
      gateway_target: "http://localhost:8000"
    },
    management: {
      service: $status.service,
      counts: $status.counts
    }
  }'

```

```output
{
  "operator_console": {
    "url": "http://localhost:3007",
    "gateway_target": "http://localhost:8000"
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
  }
}
```

```bash {image}
set -euo pipefail
rodney stop >/dev/null 2>&1 || true
rm -f "$HOME/.rodney/chrome-data/SingletonLock"
rodney start >/tmp/rodney-start.log 2>&1 || true
sleep 2
rodney open http://localhost:3007 >/dev/null
rodney waitload >/dev/null
rodney waitstable >/dev/null
rodney sleep 2 >/dev/null
rodney screenshot walkthrough-core-operator-console.png

```

![d03b54d5-2026-12-07](d03b54d5-2026-12-07.png)
