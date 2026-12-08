#!/usr/bin/env bats

# What doctor.sh reports is tested in test_doctor.bats. PATH here holds no
# Docker and no mkcert, whatever the host has.

setup() {
  export REPO_ROOT
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
  export TEST_BIN="$BATS_TEST_TMPDIR/bin"
  mkdir -p "$TEST_BIN"
  local tool
  for tool in awk basename bash cat dirname env expr head make printf sed tail tr; do
    ln -s "$(type -P "$tool")" "$TEST_BIN/$tool"
  done
}

@test "make prereqs and make doctor run the same checks" {
  local target
  for target in prereqs doctor; do
    run env PATH="$TEST_BIN" make -C "$REPO_ROOT" "$target"

    [ "$status" -ne 0 ]
    [[ "$output" == *"FAIL docker is not installed"* ]]
    [[ "$output" == *"WARN mkcert is not installed"* ]]
  done
}

@test "make ensure-certs fails when mkcert is missing" {
  run env PATH="$TEST_BIN" make -C "$REPO_ROOT" ensure-certs

  [ "$status" -ne 0 ]
  [[ "$output" == *"mkcert is required but was not found in PATH."* ]]
}
