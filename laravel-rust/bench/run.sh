#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "${SCRIPT_DIR}/../../scripts/lib/shell-cli.sh"

usage() {
  cat <<EOF
Usage: run.sh --execute <python-origin> <rust-origin> [output-dir]

Load-tests the same requests on the Python simulator and the Laravel Rust port
with ab. Prints one tab-separated row per scenario, application and concurrency.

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

shell_cli_maybe_execute_or_preview_summary usage "would load-test both gateways with ab and print one row per scenario"

if [[ "${#args[@]}" -lt 2 ]]; then
  usage >&2
  exit 1
fi

python="${args[0]}" rust="${args[1]}" out="${args[2]:-$(mktemp -d)}"
key="Ocp-Apim-Subscription-Key: hello-demo-key"

measure() { # name app origin path header concurrency requests
  local file="$out/$1-$2-c$6.txt"

  ab -q -k -n 300 -c "$6" -H "$5" "$3$4" > /dev/null 2>&1
  ab -q -k -n "$7" -c "$6" -H "$5" "$3$4" > "$file" 2>&1

  awk -v name="$1" -v app="$2" -v c="$6" -v expect="$8" '
    /^Requests per second/ { rps = $4 }
    /^Failed requests/     { failed = $3 }
    /^Non-2xx responses/   { non2xx = $3 }
    /^ +50%/ { p50 = $2 } /^ +95%/ { p95 = $2 } /^ +99%/ { p99 = $2 }
    END { printf "%s\t%s\t%s\t%.0f\t%s\t%s\t%s\t%s\n", name, app, c, rps, p50, p95, p99, failed + (expect == "2xx" ? non2xx : 0) }
  ' "$file"
}

printf 'scenario\tapp\tconcurrency\treq/s\tp50 ms\tp95 ms\tp99 ms\terrors\n'
for concurrency in 1 10 50; do
  # name | path | header | expected status class
  while IFS='|' read -r name path header expect; do
    measure "$name" python "$python" "$path" "$header" "$concurrency" 5000 "$expect"
    measure "$name" rust "$rust" "$path" "$header" "$concurrency" 50000 "$expect"
  done <<REQUESTS
refused|/hello/hello|X-None: 1|4xx
canned|/canned/reply|X-None: 1|2xx
open-proxy|/open/hello|X-None: 1|2xx
keyed-proxy|/hello/items/42?page=2|$key|2xx
REQUESTS
done
