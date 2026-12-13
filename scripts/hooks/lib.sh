#!/usr/bin/env bash
set -euo pipefail

HOOKS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC2034 # Sourced hook scripts consume this shared root.
HOOKS_REPO_ROOT="$(cd "${HOOKS_DIR}/../.." && pwd)"

hook_skip_requested() {
  [[ "${APIM_SIMULATOR_SKIP_HOOKS:-}" == "1" ]]
}

hook_print_skip_and_exit() {
  echo "WARN APIM_SIMULATOR_SKIP_HOOKS=1; skipping ${0##*/}"
  exit 0
}

hook_ok() {
  echo "OK   $*"
}

hook_warn() {
  echo "WARN $*"
}

hook_fail() {
  echo "FAIL $*" >&2
}

# A passing `make local-ci` on a clean checkout is remembered by the tree it
# checked, in a file under .git that every worktree shares and nothing pushes.
LOCAL_CI_STAMP_MAX_AGE_SECONDS=86400
# shellcheck disable=SC2034 # local-ci-stamp.sh reads this.
LOCAL_CI_STAMP_KEEP=20

local_ci_stamp_file() {
  printf '%s/apim-simulator-local-ci-passed\n' "$(git rev-parse --git-common-dir)"
}

# Whether the gate passed on this commit's tree within the last day.
local_ci_already_passed() {
  local tree stamps
  [[ "${APIM_SIMULATOR_LOCAL_CI_FRESH:-}" != "1" ]] || return 1
  tree="$(git rev-parse --verify --quiet "$1^{tree}")" || return 1
  stamps="$(local_ci_stamp_file)"
  [[ -f "${stamps}" ]] || return 1
  awk -v tree="${tree}" -v oldest="$(($(date +%s) - LOCAL_CI_STAMP_MAX_AGE_SECONDS))" \
    '$1 == tree && $2 >= oldest { found = 1 } END { exit !found }' "${stamps}"
}
