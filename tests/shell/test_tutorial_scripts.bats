#!/usr/bin/env bats

setup() {
  export ROOT
  ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
  export TUTORIAL_DIR="${ROOT}/docs/tutorials/apim-get-started"
  export TUTORIAL_CLEANUP="${TUTORIAL_DIR}/tutorial-cleanup.sh"
  export TEST_BIN="$BATS_TEST_TMPDIR/bin"
  export STATE_DIR="$BATS_TEST_TMPDIR/state"
  export CALL_LOG="$BATS_TEST_TMPDIR/calls.log"
  export APIM_EXPORT_DIR="$BATS_TEST_TMPDIR/exports"
  mkdir -p "$TEST_BIN" "$STATE_DIR"

  export APIM_BASE="http://localhost:8000"
  export APIM_CLIENT_ID="local-dev-client"
  export APIM_CLIENT_SECRET="local-dev-client-secret"
  export GRAFANA_BASE="https://lgtm.apim.127.0.0.1.sslip.io:8443"
  export OPERATOR_CONSOLE_BASE="http://localhost:3007"
  export OPENAPI_SOURCE="$BATS_TEST_TMPDIR/mock-openapi.json"
  printf '{}\n' >"$OPENAPI_SOURCE"

  cat >"$TEST_BIN/docker" <<'EOF'
#!/usr/bin/env bash
printf 'docker %s\n' "$*" >>"$CALL_LOG"
EOF
  chmod +x "$TEST_BIN/docker"

  cat >"$TEST_BIN/make" <<'EOF'
#!/usr/bin/env bash
printf 'make %s\n' "$*" >>"$CALL_LOG"
echo "Bruno collection: 11 requests passed"
EOF
  chmod +x "$TEST_BIN/make"

  cat >"$TEST_BIN/sleep" <<'EOF'
#!/usr/bin/env bash
printf 'sleep %s\n' "$*" >>"$CALL_LOG"
if [[ "${1:-}" == "16" ]]; then
  printf '0\n' >"$STATE_DIR/rate-limit-count"
fi
EOF
  chmod +x "$TEST_BIN/sleep"

  cat >"$TEST_BIN/uv" <<'EOF'
#!/usr/bin/env bash
printf 'uv %s\n' "$*" >>"$CALL_LOG"
if [[ "${1:-}" == "run" ]]; then
  shift
  if [[ "${1:-}" == "--project" ]]; then
    shift 2
  fi
  if [[ "${1:-}" == "python" && "${2:-}" == "-" ]]; then
    shift
    exec python3 "$@"
  fi
  if [[ "${1:-}" == "python" && "${2:-}" == *"/examples/apim-tutorials/workflows.py" ]]; then
    echo "Local tutorial workflow passed"
    exit 0
  fi
  if [[ "${1:-}" == "python" && "${2:-}" == *"/scripts/import_openapi.py" ]]; then
    printf '{"api_id":"tutorial-api","path":"tutorial-api","operations":["echo","health"],"import":{"diagnostics":[],"format":"openapi+json","operation_count":2,"upstream_base_url":"http://mock-backend:8080/api"}}\n'
    exit 0
  fi
fi
printf '{"api_id":"tutorial-api","path":"tutorial-api","operations":["echo","health"],"import":{"diagnostics":[],"format":"openapi+json","operation_count":2,"upstream_base_url":"http://mock-backend:8080/api"}}\n'
EOF
  chmod +x "$TEST_BIN/uv"

  cat >"$TEST_BIN/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

method="GET"
url=""
data=""
body_file=""
headers_file=""
write_format=""
declare -a request_headers=()

has_header() {
  local expected="$1"
  local item
  for item in "${request_headers[@]}"; do
    if [[ "$item" == "$expected" ]]; then
      return 0
    fi
  done
  return 1
}

header_value() {
  local expected="${1,,}"
  local item key value
  for item in "${request_headers[@]}"; do
    key="${item%%:*}"
    value="${item#*: }"
    if [[ "${key,,}" == "$expected" ]]; then
      printf '%s' "$value"
      return 0
    fi
  done
  return 1
}

while (($# > 0)); do
  case "$1" in
    -X)
      method="$2"
      shift 2
      ;;
    -H)
      request_headers+=("$2")
      shift 2
      ;;
    --data|--data-binary)
      data="$2"
      shift 2
      ;;
    -d|--data-urlencode)
      shift 2
      ;;
    -D)
      headers_file="$2"
      shift 2
      ;;
    -o)
      body_file="$2"
      shift 2
      ;;
    -w)
      write_format="$2"
      shift 2
      ;;
    -*)
      shift
      ;;
    *)
      url="$1"
      shift
      ;;
  esac
done

printf 'curl %s %s\n' "$method" "$url" >>"$CALL_LOG"

if [[ "$url" == */apim/management/* ]] && ! has_header "Authorization: Bearer test-token"; then
  echo 'curl: (22) The requested URL returned error: 401' >&2
  exit 22
fi

response_status=200
response_body='{}'
declare -a response_headers=()

policy_file="$STATE_DIR/tutorial-api-policy"
rate_limit_file="$STATE_DIR/rate-limit-count"
trace_health_id="trace-tutorial05-health"
trace_echo_id="trace-tutorial05-echo"
trace_debug_id="trace-tutorial06-health"

# Like the gateway, refuse a call to an API that requires a subscription and gets no key.
# An unmatched operation or revision is a 404 either way.
route="$url"
case "$url" in
  */mock-only/test|*"/tutorial-api;rev=2/test"|*/versioned/echo|*/path-versioned/*echo)
    header_value "ocp-apim-subscription-key" >/dev/null || route="missing-key"
    ;;
  */tutorial-api/test)
    if [[ -f "$STATE_DIR/revision-promoted" ]]; then
      header_value "ocp-apim-subscription-key" >/dev/null || route="missing-key"
    fi
    ;;
  *"/tutorial-api;rev=1/health")
    if [[ ! -f "$STATE_DIR/revision-one-offline" ]]; then
      header_value "ocp-apim-subscription-key" >/dev/null || route="missing-key"
    fi
    ;;
esac

case "$route" in
  "missing-key")
    response_status=401
    response_body='{"statusCode":401,"message":"Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API."}'
    ;;
  "http://localhost:8000/apim/management/subscriptions/tutorial-all-apis")
    response_body='{"id":"tutorial-all-apis","name":"Tutorial all APIs","state":"active","scope":"all-apis"}'
    ;;
  "http://localhost:8000/apim/oauth2/v2.0/token")
    response_body='{"token_type":"Bearer","expires_in":3600,"access_token":"test-token"}'
    ;;
  "http://localhost:8000/apim/health")
    response_body='{"status":"healthy"}'
    ;;
  "https://lgtm.apim.127.0.0.1.sslip.io:8443/api/health")
    response_body='{"database":"ok","version":"11.0.0"}'
    ;;
  "http://localhost:3007"| "http://localhost:3007/")
    response_body='<html><body>Operator console</body></html>'
    response_headers+=("content-type: text/html; charset=utf-8")
    ;;
  "http://localhost:8000/apim/management/products/tutorial-product")
    if [[ "$method" == "PUT" ]]; then
      if [[ "$data" == *'"state":"not_published"'* ]]; then echo not_published >"$STATE_DIR/product-state"; else echo published >"$STATE_DIR/product-state"; fi
    fi
    product_state="$(cat "$STATE_DIR/product-state" 2>/dev/null || echo published)"
    subscription_count=0
    if [[ "$method" == "GET" ]]; then subscription_count=1; fi
    response_body="{\"id\":\"tutorial-product\",\"name\":\"Tutorial Product\",\"require_subscription\":true,\"state\":\"$product_state\",\"subscription_count\":$subscription_count}"
    ;;
  "http://localhost:8000/apim/management/products/tutorial-product-signup")
    response_body='{"state":"published","subscriptions_limit":1,"terms":"Accept terms"}'
    ;;
  "http://localhost:8000/apim/management/subscriptions/demo-dev-tutorial-product-signup")
    rm -f "$STATE_DIR/signup-created"
    response_body='{"deleted":true}'
    ;;
  "http://localhost:8000/apim/management/subscriptions/tutorial-sub")
    if [[ "$method" == "DELETE" ]]; then
      response_body='{"deleted":true,"subscription_id":"tutorial-sub","remaining":0}'
    else
      response_body='{"id":"tutorial-sub","name":"tutorial-sub","state":"active","products":["tutorial-product"],"keys":{"primary":"tutorial-key","secondary":"tutorial-key-secondary"}}'
    fi
    ;;
  "http://localhost:8000/apim/management/subscriptions")
    response_body='{"id":"tutorial-sub","name":"tutorial-sub","state":"active","products":["tutorial-product"],"keys":{"primary":"tutorial-key","secondary":"tutorial-key-secondary"}}'
    ;;
  "http://localhost:8000/apim/management/apis/mock-only")
    response_body='{"id":"mock-only","path":"mock-only","upstream_base_url":"http://example.invalid"}'
    ;;
  "http://localhost:8000/apim/management/apis/mock-only/operations/test-call")
    response_body='{"id":"test-call","method":"GET","url_template":"/test","responses":[{"status_code":200,"representations":[{"content_type":"application/json","examples":[{"name":"ok","value":{"sampleField":"test"}}]}]}]}'
    ;;
  "http://localhost:8000/apim/management/policies/operation/mock-only:test-call")
    response_body='{"scope_type":"operation","scope_name":"mock-only:test-call","xml":"<policies><inbound><mock-response status-code=\"200\" content-type=\"application/json\" /></inbound><backend /><outbound /><on-error /></policies>"}'
    ;;
  "http://localhost:8000/mock-only/test")
    response_body='{"sampleField":"test"}'
    ;;
  "http://localhost:8000/apim/management/policies/api/tutorial-api")
    if [[ "$method" == "PUT" ]]; then
      if [[ "$data" == *"x-from-vscode"* ]]; then
        printf 'vscode\n' >"$policy_file"
    response_body='{"scope_type":"api","scope_name":"tutorial-api","xml":"<policies><inbound /><backend><forward-request /></backend><outbound><set-header name=\"x-from-vscode\" exists-action=\"override\"><value>true</value></set-header></outbound><on-error /></policies>"}'
      else
        printf 'rate-limit\n' >"$policy_file"
        printf '0\n' >"$rate_limit_file"
        response_body='{"scope_type":"api","scope_name":"tutorial-api","xml":"<policies><inbound><rate-limit-by-key calls=\"3\" renewal-period=\"15\" counter-key=\"@(context.Subscription.Id)\" /><base /></inbound><backend><base /></backend><outbound><set-header name=\"Custom\" exists-action=\"override\"><value>My custom value</value></set-header><base /></outbound><on-error><base /></on-error></policies>"}'
      fi
    else
      if [[ -f "$policy_file" ]] && [[ "$(cat "$policy_file")" == "vscode" ]]; then
        response_body='{"scope_type":"api","scope_name":"tutorial-api","xml":"<policies><inbound /><backend><forward-request /></backend><outbound><set-header name=\"x-from-vscode\" exists-action=\"override\"><value>true</value></set-header></outbound><on-error /></policies>"}'
      else
        response_body='{"scope_type":"api","scope_name":"tutorial-api","xml":"<policies><inbound><rate-limit-by-key calls=\"3\" renewal-period=\"15\" counter-key=\"@(context.Subscription.Id)\" /><base /></inbound><backend><base /></backend><outbound><set-header name=\"Custom\" exists-action=\"override\"><value>My custom value</value></set-header><base /></outbound><on-error><base /></on-error></policies>"}'
      fi
    fi
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api")
    response_body='{"id":"tutorial-api","path":"tutorial-api","upstream_base_url":"http://mock-backend:8080/api","products":["tutorial-product"],"operations":[{"id":"echo"},{"id":"health"}],"revision":"2","revisions":[{"id":"1","is_current":false},{"id":"2","is_current":true}],"releases":[{"id":"public","revision":"2"}]}'
    ;;
  "http://localhost:8000/apim/management/apis/petstore")
    response_body="$(python3 - <<'PY'
import json
print(json.dumps({"id": "petstore", "path": "petstore", "upstream_base_url": "http://mock-backend:8080/api/v3",
                  "operations": [{"id": "findPetsByStatus", "url_template": "/pet/findByStatus?status={status}"}]
                  + [{"id": f"operation{i}"} for i in range(18)]}))
PY
)"
    ;;
  "http://localhost:8000/petstore/pet/findByStatus?status=pending")
    response_body='[{"id":1,"name":"local-cat","status":"pending"}]'
    ;;
  "http://localhost:8000/petstore/pet/findByTags?tags=cat&tags=dog")
    response_body='[{"id":1},{"id":2},{"id":3}]'
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api/revisions/1")
    if [[ "$data" == *'"is_current":true'* ]]; then
      rm -f "$STATE_DIR/revision-promoted" "$STATE_DIR/revision-one-offline"
      response_body='{"id":"1","description":"Initial revision","is_current":true,"is_online":true,"definition":{"operations":{"health":{"name":"health","method":"GET","url_template":"/health"},"echo":{"name":"echo","method":"GET","url_template":"/echo"}}}}'
    else
      touch "$STATE_DIR/revision-one-offline"
      response_body='{"id":"1","description":"Initial revision","is_current":false,"is_online":false}'
    fi
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api/revisions/2")
    response_body='{"id":"2","description":"Added test operation","is_current":false,"is_online":true,"source_api_id":"service/apim-simulator/apis/tutorial-api;rev=1"}'
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api/revisions")
    response_body='[{"id":"1","is_current":false},{"id":"2","is_current":true}]'
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api/releases/public")
    if [[ "$method" == "PUT" ]]; then
      touch "$STATE_DIR/revision-promoted"
    fi
    response_body='{"id":"public","api_id":"service/apim-simulator/apis/tutorial-api;rev=2","revision":"2","notes":"Published revision"}'
    ;;
  "http://localhost:8000/apim/management/apis/tutorial-api/releases")
    response_body='[{"id":"public","revision":"2"}]'
    ;;
  "http://localhost:8000/tutorial-api/test")
    if [[ -f "$STATE_DIR/revision-promoted" ]]; then
      response_body='{"sampleField":"revision-two"}'
    else
      response_status=404
      response_body='{"statusCode":404,"message":"Resource not found"}'
    fi
    ;;
  "http://localhost:8000/tutorial-api;rev=2/test")
    response_body='{"sampleField":"revision-two"}'
    ;;
  "http://localhost:8000/tutorial-api;rev=1/health")
    if [[ -f "$STATE_DIR/revision-one-offline" ]]; then
      response_status=404
      response_body='{"statusCode":404,"message":"Resource not found"}'
    else
      response_body='{"status":"ok","path":"/api/health"}'
    fi
    ;;
  "http://localhost:8000/tutorial-api;rev=1/test"|\
  "http://localhost:8000/tutorial-api;rev=999/test")
    response_status=404
    response_body='{"statusCode":404,"message":"Resource not found"}'
    ;;
  "http://localhost:8000/apim/management/api-version-sets/public")
    response_body='{"id":"public","version_header_name":"x-api-version","versioning_scheme":"Header"}'
    ;;
  "http://localhost:8000/apim/management/apis/path-versioned-original")
    response_body='{"id":"path-versioned-original","api_version":null,"version_description":"Original","api_version_set":"tutorial-path-versions"}'
    ;;
  "http://localhost:8000/apim/management/apis/path-versioned-original/versions")
    response_body='{"id":"path-versioned-v2","api_version":"v2","products":["version-tutorial-product"],"operations":[{"id":"echo"}]}'
    printf '%s' "$data" >"$STATE_DIR/tutorial08-version-request.json"
    ;;
  "http://localhost:8000/path-versioned/echo"|\
  "http://localhost:8000/path-versioned/v2/echo")
    response_body='{"ok":true,"method":"GET","path":"/api/echo","body":""}'
    if [[ "$url" == */v2/echo ]]; then
      response_headers+=("x-version: v2")
    fi
    ;;
  "http://localhost:8000/apim/management/apis/versioned-v1")
    response_body='{"id":"versioned-v1","path":"versioned","api_version":"v1"}'
    ;;
  "http://localhost:8000/apim/management/apis/versioned-v2")
    response_body='{"id":"versioned-v2","path":"versioned","api_version":"v2"}'
    ;;
  "http://localhost:8000/apim/management/apis/versioned-v1/operations/echo"|\
  "http://localhost:8000/apim/management/apis/versioned-v2/operations/echo")
    response_body='{"id":"echo","method":"GET","url_template":"/echo"}'
    ;;
  "http://localhost:8000/versioned/echo")
    response_body='{"ok":true,"method":"GET","path":"/api/echo","body":""}'
    if has_header "x-api-version: v2"; then
      response_headers+=("x-version: v2")
    fi
    ;;
  "http://localhost:8000/apim/management/gateways/managed/listDebugCredentials")
    response_body='{"token":"debug-token","expiresAt":"2099-01-01T00:00:00+00:00"}'
    ;;
  "http://localhost:8000/apim/trace/$trace_debug_id")
    if ! has_header "Authorization: Bearer test-token"; then
      response_status=401
    fi
    response_body='{"correlation_id":"tutorial06-health","status":200,"upstream_url":"http://mock-backend:8080/api/health"}'
    ;;
  "http://localhost:8000/apim/management/traces")
    response_body='{"items":[{"trace_id":"trace-tutorial06-health","correlation_id":"tutorial06-health","status":200},{"trace_id":"trace-tutorial05-health","correlation_id":"tutorial05-health","status":200,"upstream_url":"http://mock-backend:8080/api/health"},{"trace_id":"trace-tutorial05-echo","correlation_id":"tutorial05-echo","status":200,"upstream_url":"http://mock-backend:8080/api/echo"}]}'
    ;;
  "http://localhost:8000/apim/management/status")
    response_body='{"service":{"name":"apim-simulator"},"gateway_policy_scope":{"scope_name":"gateway"}}'
    ;;
  "http://localhost:8000/apim/management/summary")
    response_body='{"service":{"counts":{"api_releases":1,"api_revisions":2,"api_version_sets":1,"apis":2,"products":2,"subscriptions":1}},"apis":[{"id":"default"},{"id":"tutorial-api"}]}'
    ;;
  "http://localhost:8000/apim/management/apis")
    response_body='[{"id":"default","path":"api"},{"id":"tutorial-api","path":"tutorial-api"}]'
    ;;
  "http://localhost:8000/tutorial-api/echo")
    response_body='{"ok":true,"method":"GET","path":"/api/echo","body":""}'
    if has_header "Apim-Debug-Authorization: debug-token"; then
      correlation="$(header_value "x-correlation-id")"
      response_headers+=("x-correlation-id: $correlation")
      response_headers+=("Apim-Trace-Id: trace-$correlation")
    fi
    ;;
  "http://localhost:8000/tutorial-api/health")
    if has_header "Apim-Debug-Authorization: debug-token"; then
      correlation="$(header_value "x-correlation-id")"
      response_body='{"status":"ok","path":"/api/health"}'
      response_headers+=("x-correlation-id: $correlation")
      response_headers+=("Apim-Trace-Id: trace-$correlation")
    elif has_header "Ocp-Apim-Subscription-Key: tutorial-key"; then
      policy_mode=""
      if [[ -f "$policy_file" ]]; then
        policy_mode="$(cat "$policy_file")"
      fi
      if [[ "$policy_mode" == "rate-limit" ]]; then
        count=0
        if [[ -f "$rate_limit_file" ]]; then
          count="$(cat "$rate_limit_file")"
        fi
        count=$((count + 1))
        printf '%s\n' "$count" >"$rate_limit_file"
        if ((count > 3)); then
          response_status=429
          response_body='{"statusCode":429,"message":"Rate limit is exceeded. Try again in 15 seconds."}'
          response_headers+=("retry-after: 15")
        else
          response_body='{"status":"ok","path":"/api/health"}'
          response_headers+=("custom: My custom value")
        fi
      else
        response_body='{"status":"ok","path":"/api/health"}'
      fi
    else
      policy_mode=""
      if [[ -f "$policy_file" ]]; then
        policy_mode="$(cat "$policy_file")"
      fi
      if [[ "$policy_mode" == "vscode" ]]; then
        response_body='{"status":"ok","path":"/api/health"}'
        response_headers+=("x-from-vscode: true")
      else
        response_status=401
        response_body='{"statusCode":401,"message":"Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API."}'
      fi
    fi
    ;;
  "http://localhost:8000/apim/management/products/portal-premium")
    response_body='{"id":"portal-premium","name":"Portal Premium","state":"published","require_subscription":true,"approval_required":true}'
    ;;
  "http://localhost:8000/apim/management/apis/portal-hello")
    response_body='{"id":"portal-hello","path":"portal-hello","products":["portal-premium"]}'
    ;;
  "http://localhost:8000/apim/management/apis/portal-hello/operations/health")
    response_body='{"id":"health","method":"GET","url_template":"/health"}'
    ;;
  "http://localhost:8000/apim/portal/editor/draft")
    if [[ "$method" == "PUT" ]]; then
      PORTAL_DATA="$data" python3 - "$STATE_DIR/portal-draft.json" <<'PYCODE'
import json
import os
import sys
site = json.loads(os.environ["PORTAL_DATA"])
for key, value in {"body_font": "system", "heading_font": "system", "button_style": "filled", "button_radius": "square"}.items():
    site.setdefault(key, value)
with open(sys.argv[1], "w") as target:
    json.dump(site, target)
PYCODE
    fi
    response_body="{\"site\":$(cat "$STATE_DIR/portal-draft.json"),\"publication\":1}"
    ;;
  "http://localhost:8000/apim/portal/editor/media")
    response_body='{"id":"tutorial-image","name":"tutorial-logo.png","url":"/apim/portal/media/tutorial-image"}'
    ;;
  "http://localhost:8000/apim/portal/editor/publish")
    cp "$STATE_DIR/portal-draft.json" "$STATE_DIR/portal-published.json"
    response_body="{\"site\":$(cat "$STATE_DIR/portal-published.json"),\"publication\":1}"
    ;;
  "http://localhost:8000/apim/portal/editor/preview")
    response_body='<!doctype html><h1>Welcome developers</h1><style>:root{--accent:#663399;--portal-body-font:Georgia;--portal-heading-font:ui-monospace;--portal-button-radius:999px;--portal-button-bg:transparent}</style>'
    ;;
  "http://localhost:8000/apim/portal/content")
    response_body="{\"site\":$(cat "$STATE_DIR/portal-published.json"),\"publication\":1}"
    ;;
  "http://localhost:8000/apim/portal/pages/getting-started")
    response_body='<!doctype html><h1>Getting started</h1><p>Request access to a product, then try an API call.</p>'
    ;;
  "http://localhost:8000/apim/portal/media/tutorial-image")
    if grep -q 'logo_url' "$STATE_DIR/portal-published.json"; then
      response_body='PNG'
    else
      response_status=404
      response_body='{"detail":"Portal media not found"}'
    fi
    ;;
  "http://localhost:8000/apim/management/subscriptions/demo-dev-portal-premium")
    if [[ "$method" == "DELETE" ]]; then
      rm -f "$STATE_DIR/portal-approved"
      response_body='{"deleted":true,"subscription_id":"demo-dev-portal-premium","remaining":0}'
    elif [[ "$method" == "PATCH" ]]; then
      : >"$STATE_DIR/portal-approved"
      response_body='{"id":"demo-dev-portal-premium","state":"active","products":["portal-premium"]}'
    else
      response_body='{"id":"demo-dev-portal-premium","state":"submitted","products":["portal-premium"]}'
    fi
    ;;
  "http://localhost:8000/apim/portal")
    response_body='<!doctype html><title>APIM portal</title><style>:root{--portal-body-font:Georgia;--portal-heading-font:ui-monospace;--portal-button-radius:999px;--portal-button-bg:transparent}</style>'
    ;;
  "http://localhost:8000/apim/portal/catalog")
    response_body='{"products":[{"id":"portal-premium","approval_required":true,"apis":[{"id":"portal-hello"}]},{"id":"version-tutorial-product","apis":[{"id":"path-versioned-original"},{"id":"path-versioned-v2"}]}]}'
    if [[ "$(cat "$STATE_DIR/product-state" 2>/dev/null || echo absent)" == "published" ]]; then
      response_body='{"products":[{"id":"tutorial-product"},{"id":"tutorial-product-signup"}]}'
    fi
    ;;
  "http://localhost:8000/apim/portal/subscriptions")
    if [[ "$method" == "POST" && "$data" == *tutorial-product-signup* ]]; then
      if [[ "$data" != *accept_terms* ]]; then
        response_status=400; response_body='{"detail":"Accept terms"}'
      elif [[ -f "$STATE_DIR/signup-created" ]]; then
        response_status=409; response_body='{"detail":"Subscription limit reached"}'
      else
        touch "$STATE_DIR/signup-created"; response_body='{"id":"demo-dev-tutorial-product-signup","state":"active"}'
      fi
    elif [[ "$method" == "POST" ]]; then
      response_body='{"id":"demo-dev-portal-premium","state":"submitted","keys":{"primary":"sub-demo-dev-portal-premium-primary","secondary":"sub-demo-dev-portal-premium-secondary"}}'
    else
      response_body='{"subscriptions":[{"id":"demo-dev-portal-premium","state":"active"},{"id":"demo-dev-tutorial-product-signup","state":"active"}]}'
    fi
    ;;
  "http://localhost:8000/portal-hello/health")
    if [[ -f "$STATE_DIR/portal-approved" ]]; then
      response_body='{"status":"ok","path":"/api/health"}'
    else
      response_status=401
      response_body='{"statusCode":401,"message":"Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription."}'
    fi
    ;;
  *)
    response_body='{}'
    ;;
esac

if [[ -n "$headers_file" ]]; then
  {
    for item in "${response_headers[@]}"; do
      printf '%s\n' "$item"
    done
  } >"$headers_file"
fi

if [[ -n "$body_file" ]]; then
  printf '%s' "$response_body" >"$body_file"
else
  printf '%s' "$response_body"
fi

if [[ -n "$write_format" ]]; then
  printf '%s' "$response_status"
fi
EOF
  chmod +x "$TEST_BIN/curl"

  export PATH="$TEST_BIN:$PATH"
}

@test "tutorial02-11 without arguments print help" {
  local script
  for script in "$TUTORIAL_DIR"/tutorial{02,03,04,05,06,07,08,09,10,11}.sh; do
    run "$script"
    [ "$status" -eq 0 ]
    [[ "$output" == *"[--setup|--execute|--verify|--dry-run]"* ]]
    [[ "$output" == *"INFO dry-run:"* ]]
  done
}

@test "tutorial-cleanup.sh stops the tutorial compose stacks" {
  run "$TUTORIAL_CLEANUP" --execute

  [ "$status" -eq 0 ]
  [[ "$output" == *"Stopping all tutorial stack variants with docker compose"* ]]
  [[ "$output" == *"Compose files:"* ]]
  [[ "$output" == *"./compose.public.yml"* ]]
  [[ "$output" == *"./compose.otel.yml"* ]]
  [[ "$output" == *"./compose.ui.yml"* ]]
  [[ "$output" == *"Running:"* ]]
  [[ "$output" == *"down --remove-orphans"* ]]

  run cat "$CALL_LOG"
  [ "$status" -eq 0 ]
  [[ "$output" == *"docker compose -f ${ROOT}/compose.yml -f ${ROOT}/compose.public.yml -f ${ROOT}/compose.otel.yml -f ${ROOT}/compose.ui.yml down --remove-orphans"* ]]
}

@test "tutorial02.sh --verify bootstraps product access" {
  run "$TUTORIAL_DIR/tutorial02.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial02.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 02 stack with docker compose"* ]]
  [[ "$output" == *"Verifying product and subscription metadata"* ]]
  [[ "$output" == *'"subscription_count": 1'* ]]
  [[ "$output" == *'"status_code": 401'* ]]
  [[ "$output" == *'Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API.'* ]]
  [[ "$output" == *'"status": "ok"'* ]]
}

@test "tutorial02.sh --verify suggests setup when state is missing" {
  cat >"$TEST_BIN/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

method="GET"
url=""

while (($# > 0)); do
  case "$1" in
    -X)
      method="$2"
      shift 2
      ;;
    -H|-D|-o|-w|--data|--data-binary|-d|--data-urlencode)
      shift 2
      ;;
    -*)
      shift
      ;;
    *)
      url="$1"
      shift
      ;;
  esac
done

printf 'curl %s %s\n' "$method" "$url" >>"$CALL_LOG"

case "$url" in
  "http://localhost:8000/apim/oauth2/v2.0/token")
    printf '{"token_type":"Bearer","expires_in":3600,"access_token":"test-token"}'
    ;;
  "http://localhost:8000/apim/management/products/tutorial-product")
    echo 'curl: (22) The requested URL returned error: 404' >&2
    exit 22
    ;;
  *)
    printf '{}'
    ;;
esac
EOF
  chmod +x "$TEST_BIN/curl"

  run "$TUTORIAL_DIR/tutorial02.sh" --verify

  [ "$status" -ne 0 ]
  [[ "$output" == *"Verification could not complete."* ]]
  [[ "$output" == *"./docs/tutorials/apim-get-started/tutorial02.sh --setup first."* ]]
}

@test "tutorial03.sh --verify configures mock-response" {
  run "$TUTORIAL_DIR/tutorial03.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial03.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 03 stack with docker compose"* ]]
  [[ "$output" == *"Verifying mocked response"* ]]
  [[ "$output" == *'"sampleField": "test"'* ]]
}

@test "tutorial04.sh --verify checks throttling" {
  run "$TUTORIAL_DIR/tutorial04.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial04.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 04 stack with docker compose"* ]]
  [[ "$output" == *'"custom_header": "My custom value"'* ]]
  [[ "$output" == *'"status_code": 429'* ]]
  [[ "$output" == *'"retry_after_present": true'* ]]
  [[ "$output" == *"Waiting 16 seconds to verify the 15-second rate-limit renewal"* ]]
  [[ "$(cat "$CALL_LOG")" == *"sleep 16"* ]]
}

@test "tutorial05.sh --verify checks grafana and traces" {
  run "$TUTORIAL_DIR/tutorial05.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial05.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 05 stack with docker compose"* ]]
  [[ "$output" == *'"database": "ok"'* ]]
  [[ "$output" == *'"correlation_id": "tutorial05-health"'* ]]
  [[ "$output" == *'"upstream_url": "http://mock-backend:8080/api/echo"'* ]]
}

@test "tutorial06.sh --verify looks up the captured trace" {
  run "$TUTORIAL_DIR/tutorial06.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial06.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 06 stack with docker compose"* ]]
  [[ "$output" == *'/apim/trace/<trace-id>'* ]]
  [[ "$output" == *'"upstream_url": "http://mock-backend:8080/api/health"'* ]]
  [[ "$output" == *'"matching_traces": 1'* ]]
}

@test "tutorial07.sh tests isolated revisions, promotion, and offline routing" {
  run "$TUTORIAL_DIR/tutorial07.sh" --setup
  [ "$status" -eq 0 ]
  [[ "$output" == *"Verifying isolation before release"* ]]
  [[ "$output" == *"Verifying release promotion"* ]]

  run "$TUTORIAL_DIR/tutorial07.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 07 stack with docker compose"* ]]
  [[ "$output" == *'"id": "public"'* ]]
  [[ "$output" == *'"revision_ids": ['* ]]
  [[ "$output" == *'"releases": ['* ]]
  [[ "$output" == *'"sampleField": "revision-two"'* ]]
  [[ "$output" == *'"status_code": 404'* ]]
  [[ "$(cat "$CALL_LOG")" == *'curl POST http://localhost:8000/tutorial-api;rev=999/test'* ]]
}

@test "tutorial08.sh clones Path version, retains Original and product catalog, and routes by header" {
  run "$TUTORIAL_DIR/tutorial08.sh" --setup
  [ "$status" -eq 0 ]
  [[ "$(cat "$STATE_DIR/tutorial08-version-request.json")" == *'"versioning_scheme":"Path"'* ]]
  [[ "$(cat "$CALL_LOG")" == *'curl POST http://localhost:8000/apim/management/apis/path-versioned-original/versions'* ]]

  run "$TUTORIAL_DIR/tutorial08.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 08 stack with docker compose"* ]]
  [[ "$output" == *'"version_header_name": "x-api-version"'* ]]
  [[ "$output" == *'"version_description": "Original"'* ]]
  [[ "$output" == *'"product_id": "version-tutorial-product"'* ]]
  [[ "$output" == *'"x_version": null'* ]]
  [[ "$output" == *'"x_version": "v2"'* ]]
}

@test "tutorial09.sh verifies draft privacy, publication, and consumer subscription loop" {
  run "$TUTORIAL_DIR/tutorial09.sh" --setup
  [ "$status" -eq 0 ]
  [[ "$output" == *"Anonymous draft image: HTTP 404"* ]]
  [[ "$output" == *'"draft_private": true'* ]]
  [[ "$output" == *"Anonymous published image: HTTP 200"* ]]

  run "$TUTORIAL_DIR/tutorial09.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 09 stack with docker compose"* ]]
  [[ "$output" == *'"status_code": 200'* ]]
  [[ "$output" == *'"product_id": "portal-premium"'* ]]
  [[ "$output" == *'"approval_required": true'* ]]
  [[ "$output" == *'"state": "active"'* ]]
  [[ "$output" == *'"status": "ok"'* ]]
  [[ "$output" == *'"site_title": "Tutorial Developer Portal"'* ]]
  [[ "$output" == *'"theme": "dark"'* ]]
  [[ "$output" == *'"body_font": "serif"'* ]]
  [[ "$output" == *'"heading_font": "monospace"'* ]]
  [[ "$output" == *'"button_style": "outline"'* ]]
  [[ "$output" == *'"button_radius": "pill"'* ]]
  [[ "$output" == *'"page": "getting-started"'* ]]
}

@test "tutorial10.sh --verify runs the Bruno authoring collection" {
  run "$TUTORIAL_DIR/tutorial10.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial10.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 10 stack with docker compose"* ]]
  [[ "$output" == *"Running Bruno CLI: import, edit settings/policies"* ]]
  [[ "$output" == *"Bruno collection: 11 requests passed"* ]]
  [[ "$(cat "$CALL_LOG")" == *"examples/apim-tutorials bruno APIM_BASE=http://localhost:8000"* ]]
}

@test "tutorial11.sh --verify exports simulator inventory" {
  run "$TUTORIAL_DIR/tutorial11.sh" --setup
  [ "$status" -eq 0 ]

  run "$TUTORIAL_DIR/tutorial11.sh" --verify

  [ "$status" -eq 0 ]
  [[ "$output" != *"Starting tutorial 11 stack with docker compose"* ]]
  [[ "$output" == *"Verifying exported inventory inputs"* ]]
  [[ "$output" == *'"api_version_sets": 1'* ]]
  [[ "$output" == *'"paths": ['* ]]
}

@test "tutorial11 verification detects inventory drift and missing exports" {
  run "$TUTORIAL_DIR/tutorial11.sh" --setup
  [ "$status" -eq 0 ]
  python3 - "$APIM_EXPORT_DIR/apis.json" <<'PYCODE'
import json
import sys
path = sys.argv[1]
with open(path) as source:
    data = json.load(source)
data[0]["path"] = "changed"
with open(path, "w") as target:
    json.dump(data, target)
PYCODE
  run "$TUTORIAL_DIR/tutorial11.sh" --verify
  [ "$status" -ne 0 ]
  rm "$APIM_EXPORT_DIR/apis.json"
  run "$TUTORIAL_DIR/tutorial11.sh" --verify
  [ "$status" -ne 0 ]
  [[ "$output" == *"run tutorial11.sh --setup first"* ]]
}
