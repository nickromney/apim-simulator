# APIM Simulator Walkthrough: Direct Public Gateway With OTEL

Generated from a live run against the local repository.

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
