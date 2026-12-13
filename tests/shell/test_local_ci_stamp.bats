#!/usr/bin/env bats

# A passing gate on a clean checkout is remembered by the tree it checked, so a
# push of that tree soon after does not run the gate again. Each test uses a
# throwaway repository and a make stub.

ZERO=0000000000000000000000000000000000000000

setup() {
  REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
  WORK="$(cd "$BATS_TEST_TMPDIR" && pwd -P)"
  export TEST_BIN="$WORK/bin"
  mkdir -p "$TEST_BIN"
  cat >"$TEST_BIN/make" <<'STUB'
#!/usr/bin/env bash
printf 'make %s at %s\n' "$*" "$(git rev-parse HEAD)"
STUB
  chmod +x "$TEST_BIN/make"

  REPO="$WORK/repo"
  mkdir -p "$REPO/scripts/hooks" "$REPO/scripts/lib"
  cp "$REPO_ROOT/scripts/hooks/lib.sh" "$REPO_ROOT/scripts/hooks/run-local-ci.sh" \
    "$REPO_ROOT/scripts/hooks/local-ci-stamp.sh" "$REPO/scripts/hooks/"
  cp "$REPO_ROOT/scripts/lib/shell-cli.sh" "$REPO/scripts/lib/"
  git -C "$REPO" init -q
  git -C "$REPO" add scripts
  commit one
  HEAD_SHA="$(git -C "$REPO" rev-parse HEAD)"
  STAMPS="$REPO/.git/apim-simulator-local-ci-passed"
}

commit() {
  git -C "$REPO" -c user.name=t -c user.email=t@example.test -c commit.gpgsign=false commit -q --allow-empty "${@:2}" -m "$1"
}

clean_env() {
  env -u APIM_SIMULATOR_LOCAL_CI_IN_PROGRESS -u APIM_SIMULATOR_SKIP_HOOKS -u APIM_SIMULATOR_LOCAL_CI_FRESH \
    -u GIT_DIR -u GIT_INDEX_FILE -u GIT_WORK_TREE PATH="$TEST_BIN:$PATH" "$@"
}

stamp() {
  (cd "$REPO" && clean_env "$REPO/scripts/hooks/local-ci-stamp.sh" --execute "$1")
}

push_head() {
  run clean_env APIM_SIMULATOR_PUSHED_REFS="refs/heads/main $(git -C "$REPO" rev-parse HEAD) refs/heads/main $ZERO" \
    "$@" "$REPO/scripts/hooks/run-local-ci.sh" --execute
}

@test "a push of a tree the gate has just passed does not run it again" {
  stamp begin
  stamp passed

  push_head

  [ "$status" -eq 0 ]
  [[ "$output" == *"already passed"* ]]
  [[ "$output" != *"make local-ci at"* ]]
}

@test "without a stamp the gate runs" {
  push_head

  [ "$status" -eq 0 ]
  [[ "$output" == *"make local-ci at $HEAD_SHA"* ]]
}

@test "a commit that changes a file after the stamp runs the gate" {
  stamp begin
  stamp passed
  echo change >"$REPO/file.txt"
  git -C "$REPO" add file.txt
  commit two

  push_head

  [[ "$output" == *"make local-ci at"* ]]
  [[ "$output" != *"already passed"* ]]
}

@test "an amended message keeps the stamp, because the tree is the same" {
  stamp begin
  stamp passed
  commit reworded --amend

  push_head

  [[ "$output" == *"already passed"* ]]
}

@test "a gate that ran with uncommitted changes leaves no stamp" {
  echo dirty >"$REPO/untracked.txt"
  stamp begin
  stamp passed
  rm "$REPO/untracked.txt"

  push_head

  [[ "$output" == *"make local-ci at $HEAD_SHA"* ]]
}

@test "a tree that changed while the gate ran leaves no stamp" {
  stamp begin
  echo change >"$REPO/file.txt"
  git -C "$REPO" add file.txt
  commit two
  stamp passed

  push_head

  [[ "$output" == *"make local-ci at"* ]]
}

@test "a stamp older than a day is not trusted" {
  tree="$(git -C "$REPO" rev-parse 'HEAD^{tree}')"
  printf '%s %s\n' "$tree" "$(($(date +%s) - 86401))" >"$STAMPS"

  push_head

  [[ "$output" == *"make local-ci at $HEAD_SHA"* ]]
}

@test "APIM_SIMULATOR_LOCAL_CI_FRESH=1 runs the gate despite a stamp" {
  stamp begin
  stamp passed

  push_head APIM_SIMULATOR_LOCAL_CI_FRESH=1

  [[ "$output" == *"make local-ci at $HEAD_SHA"* ]]
}

@test "the stamp file keeps only recent entries" {
  for i in $(seq 1 30); do
    printf '%040d %s\n' "$i" "$(date +%s)" >>"$STAMPS"
  done
  stamp begin
  stamp passed

  [ "$(wc -l <"$STAMPS" | tr -d ' ')" -le 20 ]
  grep -q "^$(git -C "$REPO" rev-parse 'HEAD^{tree}') " "$STAMPS"
}
