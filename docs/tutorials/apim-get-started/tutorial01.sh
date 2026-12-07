#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=../../../scripts/tutorial_lib.sh
source "$ROOT_DIR/scripts/tutorial_lib.sh"
stack_env_init

DOCKER_BIN="${DOCKER_BIN:-docker}"
APIM_BASE="${APIM_BASE:-$APIM_BASE_URL}"
APIM_CLIENT_ID="${APIM_CLIENT_ID:-local-dev-client}"
APIM_CLIENT_SECRET="${APIM_CLIENT_SECRET:-local-dev-client-secret}"
OPENAPI_SOURCE="${OPENAPI_SOURCE:-$ROOT_DIR/examples/mock-backend/openapi.json}"
APIM_UPSTREAM_BASE_URL="${APIM_UPSTREAM_BASE_URL-http://mock-backend:8080/api}"
OPENAPI_SOURCE_DISPLAY="${OPENAPI_SOURCE_DISPLAY:-$(stack_env_display_path "$OPENAPI_SOURCE")}"
APIM_API_ID="${APIM_API_ID:-tutorial-api}"
APIM_API_NAME="${APIM_API_NAME:-Tutorial API}"
APIM_API_PATH="${APIM_API_PATH:-tutorial-api}"
PETSTORE_SOURCE="$ROOT_DIR/tests/fixtures/openapi/petstore3-2026-10-02.json"
APIM_HEALTH_ATTEMPTS="${APIM_HEALTH_ATTEMPTS:-30}"
APIM_HEALTH_DELAY_SECONDS="${APIM_HEALTH_DELAY_SECONDS:-1}"
UV_BIN="${UV_BIN:-uv}"
EXECUTE=0
VERIFY=0
DRY_RUN=0

if [[ -n "${STACK_INSTANCE_SUFFIX:-}" ]]; then
  COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-apim-simulator-tutorial-${STACK_INSTANCE_SUFFIX}}"
  export COMPOSE_PROJECT_NAME
fi

usage() {
  cat <<EOF
Usage: ./docs/tutorials/apim-get-started/tutorial01.sh [--setup|--execute|--verify|--dry-run]

Runs tutorial step 1 for the APIM simulator.

Flags:
  --setup, --execute   Start the local stack and import the tutorial API.
  --verify             Verify the existing tutorial state without restarting it.
  --dry-run           Show this help and preview the setup action without side effects.
  --help, -h           Show this help text.

Environment overrides:
  DOCKER_BIN                   Docker CLI binary. Default: $DOCKER_BIN
  APIM_BASE                    Gateway base URL. Default: $APIM_BASE
  APIM_CLIENT_ID               Management client ID. Default: $APIM_CLIENT_ID
  APIM_CLIENT_SECRET           Management client secret. Default: the local demo client secret
  OPENAPI_SOURCE               OpenAPI file path or URL. Default: $OPENAPI_SOURCE_DISPLAY
  APIM_UPSTREAM_BASE_URL       Explicit local backend. Default: $APIM_UPSTREAM_BASE_URL
  APIM_API_ID                  API identifier to create. Default: $APIM_API_ID
  APIM_API_NAME                API display name. Default: $APIM_API_NAME
  APIM_API_PATH                Public API path. Default: $APIM_API_PATH
  APIM_HEALTH_ATTEMPTS         Health-check retry attempts. Default: $APIM_HEALTH_ATTEMPTS
  APIM_HEALTH_DELAY_SECONDS    Health-check retry delay. Default: $APIM_HEALTH_DELAY_SECONDS

Examples:
  ./docs/tutorials/apim-get-started/tutorial01.sh --setup
  ./docs/tutorials/apim-get-started/tutorial01.sh --verify
EOF
}

repo_python() {
  "$UV_BIN" run --project "$ROOT_DIR" python "$@"
}

wait_for_gateway() {
  local attempt

  for ((attempt = 1; attempt <= APIM_HEALTH_ATTEMPTS; attempt += 1)); do
    if curl -fsS "$APIM_BASE/apim/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep "$APIM_HEALTH_DELAY_SECONDS"
  done

  echo "Gateway did not become healthy at $APIM_BASE/apim/health" >&2
  return 1
}

start_stack() {
  local compose_log
  local compose_file
  local -a compose_files
  compose_log="$(mktemp)"
  compose_files=(
    "$ROOT_DIR/compose.yml"
    "$ROOT_DIR/compose.public.yml"
  )
  trap 'rm -f "$compose_log"' RETURN

  echo "Compose files:"
  for compose_file in "${compose_files[@]}"; do
    echo "  - $(stack_env_display_path "$compose_file")"
  done
  echo "Running:"
  echo "  $DOCKER_BIN compose \\"
  for compose_file in "${compose_files[@]}"; do
    echo "    -f $(stack_env_display_path "$compose_file") \\"
  done
  echo "    up --build -d"

  if ! "$DOCKER_BIN" compose \
    -f "$ROOT_DIR/compose.yml" \
    -f "$ROOT_DIR/compose.public.yml" \
    up --build -d >"$compose_log" 2>&1; then
    echo "docker compose failed while starting the tutorial 01 stack:" >&2
    cat "$compose_log" >&2
    exit 1
  fi
}

verify_api_metadata() {
  local response

  print_token_request
  # shellcheck disable=SC2016  # the variables are for the reader to expand
  echo '$ curl -sS -H "Authorization: Bearer $TOKEN" "'"$APIM_BASE"'/apim/management/apis/'"$APIM_API_ID"'"'
  response="$(management_curl "$APIM_BASE/apim/management/apis/$APIM_API_ID")"

  ACTUAL_JSON="$response" EXPECTED_API_ID="$APIM_API_ID" EXPECTED_API_PATH="$APIM_API_PATH" repo_python - <<'PY'
import json
import os
import sys

data = json.loads(os.environ["ACTUAL_JSON"])
summary = {
    "id": data.get("id"),
    "operations": sorted(item.get("id") for item in data.get("operations", [])),
    "path": data.get("path"),
    "upstream_base_url": data.get("upstream_base_url"),
}
expected = {
    "id": os.environ["EXPECTED_API_ID"],
    "operations": ["echo", "health"],
    "path": os.environ["EXPECTED_API_PATH"],
    "upstream_base_url": "http://mock-backend:8080/api",
}
if summary != expected:
    print("Metadata verification failed.", file=sys.stderr)
    print(json.dumps({"expected": expected, "actual": summary}, indent=2, sort_keys=True), file=sys.stderr)
    sys.exit(1)
print(json.dumps(summary, indent=2, sort_keys=True))
PY
}

verify_health_route() {
  local response

  echo '$ curl -sS -H "Ocp-Apim-Subscription-Key: '"$ALL_APIS_SUBSCRIPTION_KEY"'" "'"$APIM_BASE"'/'"$APIM_API_PATH"'/health"'
  response="$(gateway_get_with_subscription "/$APIM_API_PATH/health" "$ALL_APIS_SUBSCRIPTION_KEY")"

  ACTUAL_JSON="$response" repo_python - <<'PY'
import json
import os
import sys

summary = json.loads(os.environ["ACTUAL_JSON"])
expected = {"path": "/api/health", "status": "ok"}
if summary != expected:
    print("Health route verification failed.", file=sys.stderr)
    print(json.dumps({"expected": expected, "actual": summary}, indent=2, sort_keys=True), file=sys.stderr)
    sys.exit(1)
print(json.dumps(summary, indent=2, sort_keys=True))
PY
}

verify_echo_route() {
  local response

  echo '$ curl -sS -H "Ocp-Apim-Subscription-Key: '"$ALL_APIS_SUBSCRIPTION_KEY"'" "'"$APIM_BASE"'/'"$APIM_API_PATH"'/echo"'
  response="$(gateway_get_with_subscription "/$APIM_API_PATH/echo" "$ALL_APIS_SUBSCRIPTION_KEY")"

  ACTUAL_JSON="$response" repo_python - <<'PY'
import json
import os
import sys

data = json.loads(os.environ["ACTUAL_JSON"])
summary = {
    "body": data.get("body"),
    "method": data.get("method"),
    "ok": data.get("ok"),
    "path": data.get("path"),
}
expected = {
    "body": "",
    "method": "GET",
    "ok": True,
    "path": "/api/echo",
}
if summary != expected:
    print("Echo route verification failed.", file=sys.stderr)
    print(json.dumps({"expected": expected, "actual": summary}, indent=2, sort_keys=True), file=sys.stderr)
    sys.exit(1)
print(json.dumps(summary, indent=2, sort_keys=True))
PY
}

verify_petstore() {
  local metadata_file pending tags
  echo "Verifying unchanged Microsoft tutorial Petstore import"
  # The Petstore metadata is about 145 KB, over Linux's 128 KB limit on a single
  # environment string, so it goes through a file rather than the environment.
  metadata_file="$(mktemp)"
  trap 'rm -f "$metadata_file"; trap - RETURN' RETURN
  management_curl "$APIM_BASE/apim/management/apis/petstore" -o "$metadata_file"
  METADATA_FILE="$metadata_file" repo_python - <<'PY'
import json
import os
from pathlib import Path

data = json.loads(Path(os.environ["METADATA_FILE"]).read_text(encoding="utf-8"))
summary = {"id": data["id"], "operation_count": len(data["operations"]), "path": data["path"],
           "upstream_base_url": data["upstream_base_url"],
           "find_by_status_template": next(op["url_template"] for op in data["operations"]
                                          if op["id"] == "findpetsbystatus")}
expected = {"id": "petstore", "operation_count": 19, "path": "petstore",
            "upstream_base_url": "http://mock-backend:8080/api/v3",
            "find_by_status_template": "/pet/findByStatus?status={status}"}
assert summary == expected, (summary, expected)
print(json.dumps(summary, indent=2, sort_keys=True))
PY
  echo "GET $APIM_BASE/petstore/pet/findByStatus?status=pending"
  pending="$(gateway_get_with_subscription "/petstore/pet/findByStatus?status=pending" "$ALL_APIS_SUBSCRIPTION_KEY")"
  echo "GET $APIM_BASE/petstore/pet/findByTags?tags=cat&tags=dog"
  tags="$(gateway_get_with_subscription "/petstore/pet/findByTags?tags=cat&tags=dog" "$ALL_APIS_SUBSCRIPTION_KEY")"
  PENDING_JSON="$pending" TAGS_JSON="$tags" repo_python - <<'PY'
import json
import os

pending = json.loads(os.environ["PENDING_JSON"])
tags = json.loads(os.environ["TAGS_JSON"])
summary = {"pending_ids": [pet["id"] for pet in pending],
           "pending_statuses": [pet["status"] for pet in pending],
           "tag_ids": [pet["id"] for pet in tags]}
assert summary == {"pending_ids": [1], "pending_statuses": ["pending"], "tag_ids": [1, 2, 3]}, summary
print(json.dumps(summary, indent=2, sort_keys=True))
PY
}

verify_tutorial() {
  echo "Verifying imported API metadata"
  verify_api_metadata

  echo
  echo "Verifying imported API routes"
  verify_health_route
  echo
  verify_echo_route
  echo
  verify_petstore
  echo
}

run_verify_with_setup_hint() {
  local status

  set +e
  (
    set -e
    verify_tutorial
  )
  status=$?
  set -e

  if [[ "$status" -ne 0 ]]; then
    echo >&2
    echo "Verification could not complete. Ensure the relevant tutorial stack is running and run ./docs/tutorials/apim-get-started/tutorial01.sh --setup first." >&2
    exit "$status"
  fi
}

while (($# > 0)); do
  case "$1" in
    --setup|--execute)
      EXECUTE=1
      ;;
    --verify)
      VERIFY=1
      ;;
    --dry-run)
      DRY_RUN=1
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

if [[ "$EXECUTE" -eq 1 && "$VERIFY" -eq 1 ]]; then
  echo "Choose either --setup/--execute or --verify." >&2
  usage >&2
  exit 2
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  usage
  echo "INFO dry-run: would run $(basename "$0") setup; use --verify for read-only validation"
  exit 0
fi

if [[ "$EXECUTE" -eq 0 && "$VERIFY" -eq 0 ]]; then
  usage
  echo "INFO dry-run: would run $(basename "$0") setup; use --verify for read-only validation"
  exit 0
fi

if [[ "$VERIFY" -eq 1 ]]; then
  run_verify_with_setup_hint
  exit 0
fi

echo "Starting tutorial 01 stack with docker compose"
start_stack

echo "Waiting for gateway health at $APIM_BASE/apim/health"
wait_for_gateway

echo "Importing OpenAPI source into API '$APIM_API_ID'"
APIM_BASE_URL="$APIM_BASE" \
APIM_CLIENT_ID="$APIM_CLIENT_ID" APIM_CLIENT_SECRET="$APIM_CLIENT_SECRET" \
OPENAPI_SOURCE="$OPENAPI_SOURCE" \
APIM_API_ID="$APIM_API_ID" \
APIM_API_NAME="$APIM_API_NAME" \
APIM_API_PATH="$APIM_API_PATH" \
APIM_UPSTREAM_BASE_URL="$APIM_UPSTREAM_BASE_URL" \
repo_python "$ROOT_DIR/scripts/import_openapi.py"
echo
echo "Importing unchanged Microsoft tutorial Petstore fixture (OpenAPI 3.0.4)"
APIM_BASE_URL="$APIM_BASE" \
APIM_CLIENT_ID="$APIM_CLIENT_ID" APIM_CLIENT_SECRET="$APIM_CLIENT_SECRET" \
OPENAPI_SOURCE="$PETSTORE_SOURCE" \
APIM_API_ID=petstore \
APIM_API_NAME="Swagger Petstore - OpenAPI 3.0" \
APIM_API_PATH=petstore \
APIM_UPSTREAM_BASE_URL=http://mock-backend:8080/api/v3 \
repo_python "$ROOT_DIR/scripts/import_openapi.py"
echo
create_all_apis_subscription
echo
echo "Setup complete. Run ./docs/tutorials/apim-get-started/tutorial01.sh --verify to validate the imported API."
