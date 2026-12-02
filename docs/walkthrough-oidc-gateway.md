# APIM Simulator Walkthrough: OIDC Gateway

Generated from a live run against the local repository.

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
    "CreatedAt": "2026-12-02 14:05:09 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "f126ad23c4aa",
    "Image": "apim-simulator:latest",
    "Labels": "com.docker.dhi.flavor=,com.docker.dhi.shell=,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.dhi.title=Python 3.13.x,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2,desktop.docker.io/ports/8000/tcp=127.0.0.1:8000,com.docker.compose.config-hash=692137260e972031cf16cb5c8fa87d3420d124ba1736c040eec1457ff95e60de,com.docker.compose.image=sha256:01a04a23ebe32e4ea658b460725ec230413463aa32d60f1fde7902213c98cf9f,com.docker.compose.version=5.7.1,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.entitlement=public,com.docker.dhi.name=dhi/python,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.compose.project.working_dir=.,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.distro=debian-13,com.docker.dhi.package-manager=,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.compose.container-number=1,com.docker.compose.depends_on=keycloak:service_healthy:false,mock-backend:service_started:false,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,com.docker.compose.service=apim-simulator",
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
    "CreatedAt": "2026-12-02 14:05:09 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "healthy",
    "ID": "39af235b8147",
    "Image": "quay.io/keycloak/keycloak:26.4.7@sha256:9409c59bdfb65dbffa20b11e6f18b8abb9281d480c7ca402f51ed3d5977e6007",
    "Labels": "com.docker.compose.oneoff=False,com.docker.compose.version=5.7.1,desktop.docker.io/binds/1/Source=./examples/subnet-calculator/keycloak/realm-export.json,desktop.docker.io/ports.scheme=v2,release=,vcs-type=git,vendor=https://www.keycloak.org/,com.docker.compose.depends_on=,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,io.buildah.version=1.41.4,io.openshift.tags=keycloak security identity,org.opencontainers.image.created=2025-12-01T08:14:24.495Z,com.docker.compose.service=keycloak,desktop.docker.io/binds/1/Target=/opt/keycloak/data/import/realm-export.json,distribution-scope=public,io.k8s.display-name=Keycloak Server,io.openshift.expose-services=,maintainer=https://www.keycloak.org/,url=https://www.keycloak.org/,vcs-ref=,com.redhat.build-host=,description=Keycloak Server Image,org.opencontainers.image.documentation=https://www.keycloak.org/documentation,com.docker.compose.project=apim-simulator,desktop.docker.io/ports/8080/tcp=127.0.0.1:8180,io.k8s.description=Keycloak Server Image,org.opencontainers.image.description=,org.opencontainers.image.source=https://github.com/keycloak-rel/keycloak-rel,org.opencontainers.image.title=keycloak-rel,architecture=aarch64,com.docker.compose.config-hash=4e58df1ffdd0d9b39353b97f371ee35159fc582fe62aed8f08d4d2d02166bfa8,name=keycloak,org.opencontainers.image.licenses=Apache-2.0,org.opencontainers.image.revision=aa3baec457ee0cdfdff6de1ce256319180a76ee6,org.opencontainers.image.version=26.4.7,version=26.4.7,com.docker.compose.container-number=1,com.redhat.component=,com.redhat.license_terms=,cpe=cpe:/a:redhat:enterprise_linux:9::appstream,summary=Keycloak Server Image,build-date=2025-11-12T17:00:10Z,com.docker.compose.image=sha256:ac7819362ef7621aa7226e565b2a45f7c1a397b1b3711aa8348fccf495a4194c,com.docker.compose.project.working_dir=.,desktop.docker.io/binds/1/SourceKind=hostFile,org.opencontainers.image.url=https://github.com/keycloak-rel/keycloak-rel",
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
    "Status": "Up 12 seconds (healthy)"
  },
  {
    "Command": "\"python server.py\"",
    "CreatedAt": "2026-12-02 14:05:09 +0000 GMT",
    "Engine": "",
    "ExitCode": 0,
    "Health": "",
    "ID": "475e3ace2714",
    "Image": "apim-simulator-mock-backend:latest",
    "Labels": "com.docker.compose.container-number=1,com.docker.compose.project.config_files=./compose.yml,./compose.public.yml,./compose.oidc.yml,com.docker.dhi.entitlement=public,com.docker.dhi.url=https://dhi.io/catalog/python,com.docker.compose.config-hash=815e10da41b3af6176108902ed23ffc47edfaf9c27a33e160094fa0330e92164,com.docker.compose.depends_on=,com.docker.compose.service=mock-backend,com.docker.dhi.compliance=cis,com.docker.dhi.date.release=2024-10-07,com.docker.dhi.definition=image/python/debian-13/3.13,com.docker.dhi.title=Python 3.13.x,com.docker.compose.oneoff=False,com.docker.compose.project=apim-simulator,com.docker.dhi.chain-id=sha256:398994fa662f55d932e52054134517cd12dd5ce16d2990451128c033193bd6e0,com.docker.dhi.created=2026-11-21T01:54:14Z,com.docker.dhi.distro=debian-13,com.docker.dhi.flavor=,com.docker.dhi.name=dhi/python,com.docker.dhi.package-manager=,com.docker.compose.image=sha256:19d0ce5a8906530717db30f57d885224b17d438d16b4af1d44d160fe521bfccc,com.docker.compose.project.working_dir=.,com.docker.compose.version=5.7.1,com.docker.dhi.date.end-of-life=2029-10-31,com.docker.dhi.shell=,com.docker.dhi.variant=runtime,com.docker.dhi.version=3.13.18-debian13,desktop.docker.io/ports.scheme=v2",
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
