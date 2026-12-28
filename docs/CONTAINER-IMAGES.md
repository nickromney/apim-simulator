# Container images and hardening

How the stacks' containers are built and locked down, and how to build without
a `dhi.io` sign-in. The gateway serves the developer portal and the operator
console itself, from `app/console/`, so neither has an image or a port of its
own.

## Sign in for the default images

The Python and nginx runtime images are
[Docker Hardened Images](https://docs.docker.com/dhi/), which need one sign-in:

```bash
docker login dhi.io
```

`make prereqs` checks the login and prints the fix when it is missing. After
signing in, `make up` pulls and builds the images. The Node build stage of the
todo demo's frontend uses the upstream Node image, because the hardened `node`
image has no `npm`.

## Use public images instead

To build without a `dhi.io` account, create a local override file:

```bash
cp .env.example .env
```

Then uncomment the upstream overrides. Each is pinned by digest in `.env.example`:

- `EDGE_PROXY_IMAGE` and `NGINX_RUNTIME_IMAGE`: `nginx:1.31.11-alpine`
- `PYTHON_BUILD_IMAGE` and `PYTHON_RUNTIME_IMAGE`: `python:3.13-slim`
- `SMOKE_RUNNER_IMAGE`: `python:3.13-slim`

Run `make up` again; the stack builds from the public images and behaves the
same. The [APIOps tutorial](APIOPS.md) and the
[first tutorial](tutorials/apim-get-started/01-import-your-first-api.md) point
here for the same reason.

## What the containers do

By default, the stateless services run with:

- `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `tmpfs` for
  writable scratch paths, and `init: true` where it helps process handling
- non-root users in the Python and nginx containers
- read-only root filesystems for the gateway, mock backend, MCP example, hello
  example, todo API, todo frontend, and edge proxy
- read-only roots for the [LGTM](https://github.com/grafana/docker-otel-lgtm)
  container and the private smoke runner, with writable state moved onto named
  volumes or `tmpfs`

Keycloak is the main exception. Its `start-dev` mode rebuilds Quarkus artifacts
on startup, so a read-only root would need a custom optimised image.

## Keeping the images honest

- Every external image is pinned as `tag@sha256:<digest>`, one digest per tag
  across the repository, and only releases at least seven days old are adopted.
  `tests/test_version_pins.py` enforces the pins.
- The `uv` and `deps` stages of every uv-based example Dockerfile match the root
  `Dockerfile`, so all Python images share one venv layer.
  `tests/test_container_hardening.py` enforces it.
- `make scan` builds the gateway image and fails on a fixable HIGH or CRITICAL
  finding from Trivy. Run it after changing `Dockerfile`, `pyproject.toml` or
  `uv.lock`; it is not part of `make local-ci`.
- Tagged releases build from the Docker Hardened Image profile and publish an
  image and a runtime source archive. See
  [release artifacts](../CONTRIBUTING.md#release-artifacts).
