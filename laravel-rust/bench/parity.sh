#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "${SCRIPT_DIR}/../../scripts/lib/shell-cli.sh"

usage() {
  cat <<EOF
Usage: parity.sh --execute <python-origin> <rust-origin>

Sends the same requests to the Python simulator and the Laravel Rust port and
compares status, policy-set headers and body. Exits 1 when any answer differs.

$(shell_cli_standard_options)
EOF
}

shell_cli_init_standard_flags
args=()
while [[ $# -gt 0 ]]; do
  if shell_cli_handle_standard_flag usage "$1"; then
    shift
    continue
  fi
  case "$1" in
    -*)
      shell_cli_unknown_flag "$(shell_cli_script_name)" "$1"
      usage >&2
      exit 1
      ;;
    *)
      args+=("$1")
      shift
      ;;
  esac
done

shell_cli_maybe_execute_or_preview_summary usage "would send eleven requests to both gateways and compare the answers"

if [[ "${#args[@]}" -lt 2 ]]; then
  usage >&2
  exit 1
fi

python="${args[0]}" rust="${args[1]}" failed=0

answer() { # origin target key
  # Each gateway names its own origin in the realm, so that is replaced; headers are sorted.
  curl -s -i ${3:+-H "Ocp-Apim-Subscription-Key: $3"} "$1$2" | tr -d '\r' | sed "s|$1|ORIGIN|" |
    awk 'NR == 1 { print "0 " $2 } /^(x-hello-policy|www-authenticate|content-type):/ { print "1 " tolower($0) } body { print "2 " $0 } /^$/ { body = 1 }' | sort
}

while IFS='|' read -r target key; do
  if [ "$(answer "$python" "$target" "$key")" = "$(answer "$rust" "$target" "$key")" ]; then
    echo "same    $target${key:+ (key $key)}"
  else
    echo "DIFFER  $target${key:+ (key $key)}"
    diff <(answer "$python" "$target" "$key") <(answer "$rust" "$target" "$key") | sed 's/^/        /' || true
    failed=1
  fi
done <<'REQUESTS'
/open/hello|
/hello/hello|
/hello/hello|hello-demo-key
/hello/hello|hello-demo-key-secondary
/hello/hello|wrong
/hello/hello?subscription-key=hello-demo-key|
/hello/items/42?a=b%20c|hello-demo-key
/HELLO/Hello|hello-demo-key
/hello/nothing|hello-demo-key
/nowhere/x|
/canned/reply|
REQUESTS

exit "$failed"
