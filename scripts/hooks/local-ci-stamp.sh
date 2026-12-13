#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/hooks/lib.sh
source "${SCRIPT_DIR}/lib.sh"
# shellcheck disable=SC1091
source "${HOOKS_REPO_ROOT}/scripts/lib/shell-cli.sh"

usage() {
  cat <<EOF
Usage: ${0##*/} [--dry-run] [--execute] begin|passed

Remembers that make local-ci passed, so the pre-push hook does not run it
again on the same files. make local-ci calls "begin" first and "passed" last.

begin   notes the tree of the checkout the gate is about to check, if it has
        no uncommitted changes.
passed  records that tree as passed, if the checkout still has no uncommitted
        changes and is still at the tree noted by "begin".

The record is the tree's hash, so a reworded or rebased commit with the same
files still counts, and any changed file does not. It is trusted for a day.
Run with APIM_SIMULATOR_LOCAL_CI_FRESH=1 to make the hook check again anyway.

$(shell_cli_standard_options)
EOF
}

preview() {
  shell_cli_print_dry_run_summary "would note or record the checked tree under .git (${SHELL_CLI_ARGS[*]:-no step given})"
}

shell_cli_parse_standard_only usage "$@" || exit 2
shell_cli_maybe_execute_or_preview usage preview

if [[ "${SHELL_CLI_ARG_COUNT}" -ne 1 ]]; then
  usage >&2
  exit 2
fi

# Run from the checkout being checked, which may be a worktree of this repository.
clean_tree() {
  [[ -z "$(git status --porcelain)" ]] && git rev-parse 'HEAD^{tree}'
}

running="$(git rev-parse --git-dir)/apim-simulator-local-ci-running"

case "${SHELL_CLI_ARGS[0]}" in
  begin)
    rm -f "${running}"
    if tree="$(clean_tree)"; then
      printf '%s\n' "${tree}" >"${running}"
    fi
    ;;
  passed)
    [[ -f "${running}" ]] || exit 0
    noted="$(cat "${running}")"
    rm -f "${running}"
    if tree="$(clean_tree)" && [[ "${tree}" == "${noted}" ]]; then
      stamps="$(local_ci_stamp_file)"
      {
        if [[ -f "${stamps}" ]]; then grep -v "^${tree} " "${stamps}" || true; fi
        printf '%s %s\n' "${tree}" "$(date +%s)"
      } | tail -n "${LOCAL_CI_STAMP_KEEP}" >"${stamps}.new"
      mv "${stamps}.new" "${stamps}"
      hook_ok "local CI gate passed for tree ${tree}; a push of these files within a day will not run it again"
    fi
    ;;
  *)
    shell_cli_unexpected_arg "$(shell_cli_script_name)" "${SHELL_CLI_ARGS[0]}"
    exit 2
    ;;
esac
