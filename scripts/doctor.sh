#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=/dev/null
source "${SCRIPT_DIR}/lib/shell-cli.sh"

# shellcheck disable=SC2329 # invoked by name through the shell_cli_* helpers
usage() {
  cat <<'EOF'
Usage: ./scripts/doctor.sh [--dry-run] [--execute]

Checks this machine can run the simulator and says how to fix anything that
is missing. Runs every check, even after one fails. Changes nothing.

FAIL means `make up` will not work until it is fixed.
WARN means some stacks, smoke tests or developer commands will not work.

Examples:
  ./scripts/doctor.sh --execute
  make prereqs

Options:
  --dry-run  List the checks and exit
  --execute  Run the checks
  -h, --help Show this message
EOF
}

# Running a tool to check it must not make mise or uv download it.
export MISE_EXEC_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0
export UV_PYTHON_DOWNLOADS=never
# `terraform version` otherwise looks for a newer release.
export CHECKPOINT_DISABLE=1

failures=0
warnings=0

ok() { printf 'OK   %s\n' "$1"; }
warn() {
  warnings=$((warnings + 1))
  printf 'WARN %s\n' "$1"
  [[ -z "${2:-}" ]] || printf '     fix: %s\n' "$2"
}
fail() {
  failures=$((failures + 1))
  printf 'FAIL %s\n' "$1"
  [[ -z "${2:-}" ]] || printf '     fix: %s\n' "$2"
}
have() { command -v "$1" >/dev/null 2>&1; }

# Run the tool rather than look for it: a mise or asdf shim can be on PATH with
# no version behind it.
works() {
  case "$1" in
    gitleaks | go | lefthook | terraform) "$1" version ;;
    mkcert) mkcert -version ;;
    *) "$1" --version ;;
  esac >/dev/null 2>&1
}

# Why a tool that does not work does not work.
problem() {
  if have "$1"; then
    printf '%s is on PATH but does not run' "$1"
  else
    printf '%s is not installed' "$1"
  fi
}

# install_hint TOOL URL
install_hint() {
  local package="$1"
  case "$1" in
    markdownlint) package="markdownlint-cli2" ;;
    npm) package="node" ;;
  esac

  if have mise; then
    printf 'mise use --global %s' "${package}"
  elif have brew; then
    [[ "$1" != terraform ]] || package="hashicorp/tap/terraform"
    printf 'brew install %s' "${package}"
  else
    printf 'see %s' "$2"
  fi
}

# The value a .env file sets for a variable, or nothing. Compose reads .env, so
# this is what `make up` will use.
ENV_FILE="${DOCTOR_ENV_FILE:-${REPO_ROOT}/.env}"
env_file_value() {
  local name="$1"
  [[ -f "${ENV_FILE}" ]] || return 0
  sed -n "s/^[[:space:]]*${name}=//p" "${ENV_FILE}" | tail -n 1
}

check_docker() {
  local engine major

  if ! works docker; then
    fail "$(problem docker)" "install Docker Desktop (or Docker Engine 25+): https://docs.docker.com/get-docker/"
    return 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    fail "the docker compose plugin is not available" "install Docker Compose v2: https://docs.docker.com/compose/install/"
  else
    ok "docker compose $(docker compose version --short 2>/dev/null)"
  fi
  if ! docker info >/dev/null 2>&1; then
    fail "the Docker daemon is not running" "start Docker Desktop, then run make prereqs again"
    return 1
  fi

  engine="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  major="${engine%%.*}"
  if [[ "${major}" =~ ^[0-9]+$ ]] && [[ "${major}" -ge 25 ]]; then
    ok "Docker Engine ${engine}"
  else
    fail "Docker Engine 25 or later is required (found ${engine:-unknown}); the healthchecks use start_interval" \
      "update Docker Desktop or Docker Engine"
  fi

  if docker buildx version >/dev/null 2>&1; then
    ok "docker buildx $(docker buildx version 2>/dev/null | awk '{print $2}')"
  else
    fail "docker buildx is not available; the Dockerfiles need BuildKit" "install the buildx plugin: https://docs.docker.com/build/install-buildx/"
  fi
}

check_image_source() {
  local runtime_image origin=".env"
  # Compose prefers a variable set in the shell over the same one in .env.
  if [[ -n "${PYTHON_RUNTIME_IMAGE:-}" ]]; then
    runtime_image="${PYTHON_RUNTIME_IMAGE}"
    origin="PYTHON_RUNTIME_IMAGE"
  else
    runtime_image="$(env_file_value PYTHON_RUNTIME_IMAGE)"
  fi

  if [[ -n "${runtime_image}" && "${runtime_image}" != dhi.io/* ]]; then
    ok "using stock images from ${origin} (${runtime_image%%@*}); no dhi.io login needed"
    return 0
  fi
  if ! works uv || ! uv python find --no-project >/dev/null 2>&1; then
    warn "cannot check the dhi.io login without uv and Python" "fix uv and Python (see below), then run make prereqs again"
    return 0
  fi
  if uv run --quiet --no-project python "${SCRIPT_DIR}/check_docker_registry_auth.py" \
    dhi.io "Docker Hardened Images (dhi.io)" 2>/dev/null; then
    return 0
  fi
  fail "not logged in to dhi.io, so the default images cannot be pulled" \
    "run: docker login dhi.io   (or use stock images: cp .env.example .env and uncomment the image overrides)"
}

check_uv_and_python() {
  local wanted found

  if ! works uv; then
    warn "$(problem uv); smoke tests, make test and make lint need it" \
      "$(install_hint uv https://docs.astral.sh/uv/getting-started/installation/)"
    return 0
  fi
  ok "uv $(uv --version | awk '{print $2}')"

  wanted="$(tr -d '[:space:]' <"${REPO_ROOT}/.python-version")"
  if found="$(cd "${REPO_ROOT}" && uv python find --no-python-downloads "${wanted}" 2>/dev/null)"; then
    ok "Python ${wanted} for local tools ($("${found}" -c 'import platform; print(platform.python_version())'))"
  else
    warn "Python ${wanted} is not installed; uv will download it on first use" "or install it now: uv python install ${wanted}"
  fi
}

check_mkcert() {
  local caroot

  if ! works mkcert; then
    warn "$(problem mkcert); the TLS, edge and OpenTelemetry stacks need it" \
      "$(install_hint mkcert https://github.com/FiloSottile/mkcert#installation), then run: mkcert -install"
    return 0
  fi
  caroot="$(mkcert -CAROOT 2>/dev/null || true)"
  if [[ -n "${caroot}" && -f "${caroot}/rootCA.pem" && -f "${caroot}/rootCA-key.pem" ]]; then
    ok "mkcert local CA is ready"
  else
    warn "mkcert is installed but its local CA is not ready" "run: mkcert -install"
  fi
}

# The Compose project `make up` uses; mirrors compose_project_args in the Makefile.
make_up_project() {
  local directory="${REPO_ROOT##*/}"
  if [[ -n "${STACK_SLOT:-}" ]]; then
    printf 'apim-simulator-core-s%s' "${STACK_SLOT}"
  elif [[ "${PORT_OFFSET:-0}" != 0 ]]; then
    printf 'apim-simulator-core-o%s' "${PORT_OFFSET}"
  else
    printf '%s' "${COMPOSE_PROJECT_NAME:-${directory}}" | tr '[:upper:]' '[:lower:]'
  fi
}

# Whether the stack `make up` starts is what publishes this port. `make up`
# updates that stack in place, so the port is not a problem.
published_by_make_up() {
  [[ -n "$(docker ps --quiet --filter "publish=$1" \
    --filter "label=com.docker.compose.project=$(make_up_project)" 2>/dev/null)" ]]
}

# check_ports fail|warn DESCRIPTION PORT...
check_ports() {
  local level="$1" what="$2" busy port taken="" ours=""
  shift 2

  if ! have lsof && ! have ss; then
    warn "cannot check host ports: neither lsof nor ss is installed"
    return 0
  fi
  # check-host-ports.sh exits 1 when a port is busy; that is a finding, not an error.
  busy="$({ "${SCRIPT_DIR}/check-host-ports.sh" --execute "$@" 2>&1 || true; } |
    sed -n 's/^FAIL host port \([0-9]*\) .*/\1/p' | tr '\n' ' ')"
  for port in ${busy}; do
    if [[ "${level}" == fail ]] && published_by_make_up "${port}"; then
      ours="${ours} ${port}"
    else
      taken="${taken} ${port}"
    fi
  done
  if [[ -n "${taken}" ]]; then
    "${level}" "${what} host ports already in use:${taken}" \
      "stop whatever is listening (make down, if it is an earlier stack), or see: make help-stacks"
  elif [[ -n "${ours}" ]]; then
    ok "${what} is already running on host ports${ours}"
  else
    ok "${what} host ports are free ($*)"
  fi
}

check_node() {
  local wanted version

  wanted="$(sed -n 's/^ARG TODO_FRONTEND_BUILD_IMAGE=node:\([0-9]*\).*/\1/p' "${REPO_ROOT}/examples/todo-app/frontend-astro/Dockerfile" | head -n 1)"
  if ! works node; then
    warn "$(problem node); make test and make frontend-check need it" "install Node.js ${wanted}"
    return 0
  fi
  version="$(node --version)"
  version="${version#v}"
  if [[ "${version%%.*}" == "${wanted}" ]]; then
    ok "node ${version}"
  else
    warn "node ${version} found; the todo demo image builds with Node.js ${wanted}, so make frontend-check may differ from the image build" \
      "install Node.js ${wanted}"
  fi
}

# check_tool TOOL WHAT_NEEDS_IT URL
check_tool() {
  if works "$1"; then
    ok "$1"
  else
    warn "$(problem "$1"); $2 will not work" "$(install_hint "$1" "$3")"
  fi
}

check_contributor_tools() {
  check_tool bats "make test" https://bats-core.readthedocs.io/en/stable/installation.html
  check_tool gitleaks "make local-ci" https://github.com/gitleaks/gitleaks#installing
  check_tool go "make local-ci" https://go.dev/doc/install
  check_tool jq "make test-todo-postman" https://jqlang.org/download/
  check_tool lefthook "make hooks" https://lefthook.dev/
  # make lint uses either of these, and skips Markdown when there is neither.
  if works markdownlint || works markdownlint-cli2; then
    ok "markdownlint"
  else
    warn "$(problem markdownlint); make lint will skip Markdown" \
      "$(install_hint markdownlint https://github.com/DavidAnson/markdownlint-cli2#install)"
  fi
  check_tool npm "make frontend-check and the todo demo's client tests" https://nodejs.org/en/download
  check_tool shellcheck "make lint and the commit hook" https://www.shellcheck.net/
  check_tool terraform "make local-ci" https://developer.hashicorp.com/terraform/install
  check_tool yamllint "make lint" https://yamllint.readthedocs.io/
}

shell_cli_init_standard_flags
while [[ $# -gt 0 ]]; do
  if shell_cli_handle_standard_flag usage "$1"; then
    shift
    continue
  fi
  shell_cli_unknown_flag "$(shell_cli_script_name)" "$1"
  exit 1
done

shell_cli_maybe_execute_or_preview_summary usage \
  "would check Docker, buildx, the dhi.io login, host ports, uv and Python, mkcert, node and contributor tools"

printf 'Required for make up:\n'
if check_docker; then
  check_image_source
fi
check_ports fail "make up" "${APIM_GATEWAY_PORT:-8000}"
printf '\nOptional, for some stacks and commands:\n'
check_uv_and_python
check_mkcert
check_ports warn "other stacks'" \
  "${TODO_FRONTEND_PORT:-3000}" "${OTEL_GRPC_PORT:-4317}" "${OTEL_HTTP_PORT:-4318}" "${AWS_GATEWAY_PORT:-4566}" \
  "${APIM_SERVING_GATEWAY_PORT:-8001}" "${EDGE_TLS_HTTP_PORT:-8080}" "${EDGE_HTTP_PORT:-8088}" \
  "${KEYCLOAK_PORT:-8180}" "${GRAFANA_PORT:-8443}" "${EDGE_TLS_PORT:-9443}"
check_node
printf '\nOptional, for changing the simulator:\n'
check_contributor_tools

printf '\n'
if [[ "${failures}" -gt 0 ]]; then
  printf '%d problem(s) to fix before make up will work, %d warning(s).\n' "${failures}" "${warnings}"
  exit 1
fi
if [[ "${warnings}" -gt 0 ]]; then
  printf 'Ready for make up, with %d warning(s).\n' "${warnings}"
else
  printf 'Ready for make up.\n'
fi
