#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# shellcheck source=/dev/null
source "${SCRIPT_DIR}/lib/shell-cli.sh"

# shellcheck disable=SC2329 # invoked by name through the shell_cli_* helpers
usage() {
  cat <<'EOF'
Usage: ./scripts/scan-image.sh [--dry-run] [--execute] [IMAGE]

Scans a built image and the Dockerfile with Trivy. Full reports, fixable or
not, go to .run/scan/. The script fails only on a HIGH or CRITICAL
vulnerability that already has a fix, a secret in the image, or a Dockerfile
misconfiguration.

Examples:
  ./scripts/scan-image.sh --execute
  ./scripts/scan-image.sh --execute apim-simulator:scan

Defaults:
  IMAGE            apim-simulator:scan
  SCAN_FAIL_ON     HIGH,CRITICAL
  SCAN_OUTPUT_DIR  .run/scan

Options:
  --dry-run  Show what would be scanned and exit
  --execute  Run the scan
  -h, --help Show this message
EOF
}

shell_cli_init_standard_flags
image=""
while [[ $# -gt 0 ]]; do
  if shell_cli_handle_standard_flag usage "$1"; then
    shift
    continue
  fi

  case "$1" in
    -*)
      shell_cli_unknown_flag "$(shell_cli_script_name)" "$1"
      exit 1
      ;;
    *)
      image="$1"
      shift
      ;;
  esac
done

image="${image:-apim-simulator:scan}"
fail_on="${SCAN_FAIL_ON:-HIGH,CRITICAL}"
report_dir="${SCAN_OUTPUT_DIR:-.run/scan}"

shell_cli_maybe_execute_or_preview_summary usage \
  "would scan ${image} and the Dockerfile with Trivy, failing on fixable ${fail_on}; reports to ${report_dir}"

command -v trivy >/dev/null 2>&1 || {
  echo "trivy is required for make scan (https://trivy.dev)" >&2
  exit 1
}
mkdir -p -- "${report_dir}"

# Everything found, fixable or not, for the record.
trivy image --image-src docker --scanners vuln,secret --image-config-scanners misconfig \
  --format json --output "${report_dir}/trivy-image.json" "${image}"
trivy image --image-src docker --scanners vuln --format cyclonedx \
  --output "${report_dir}/sbom.cdx.json" "${image}"
printf 'Reports written to %s\n' "${report_dir}"

# The gate.
trivy image --image-src docker --scanners vuln,secret --ignore-unfixed \
  --severity "${fail_on}" --exit-code 1 "${image}"
trivy config --exit-code 1 Dockerfile

if command -v hadolint >/dev/null 2>&1; then
  hadolint Dockerfile
fi
