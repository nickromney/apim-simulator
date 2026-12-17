# Handover, 17 December 2026

For the next agents. Read [AGENTS.md](../AGENTS.md) first; this page holds only what it
doesn't. Delete the page, or replace it, when it goes out of date.

## Where things stand

- `main` is at `23d990a` (#168). There are no open pull requests or issues, and `main` is
  the only branch on GitHub.
- The local gate passed on the files in that commit. `make scan`, `make verify`, the todo
  example's tests and the gateway benchmarks were not run on it.
- #162 to #168 matched the simulator to a live Developer-tier service: CORS, API
  selection, products, keys, GraphQL, `context` members and `set-header` values. The
  recordings are described in [the capture notes](../tests/fixtures/azure_capture/README.md)
  and are replayed as tests.
- The temporary APIs, products, keys and relay pods used for recording are deleted. The
  service itself was still up on 17 December.

## Next, in this order

1. **Base image update, from 19 December.** `make scan` last failed on 8 fixable HIGH
   findings in glibc, OpenSSL and zstd, all in the base image. The rebuilt images reach the
   seven-day minimum age that day. Done when `make scan` passes with the new digests.
2. **Run what the gate leaves out.** #168 rewrote GraphQL and changed error replies and
   headers. Run `make verify`; then, with `make up-todo-otel` running, `make test-todo-bruno`,
   `make test-todo-postman` and `make test-todo-e2e`. Then compare the gateway benchmarks
   with `950e549`, the commit before it, following
   [the agent notes](GATEWAY-OPTIMIZATION-LEARNINGS.md).
3. **Failed Dependabot jobs.** The `docker`, `docker_compose` and one `uv` job failed on 14
   and 15 December. Nobody has found out why. Until they work, look for image updates by hand.
4. **`refactor/isomorphic-simplify`.** A local branch with 5 commits that exist nowhere
   else. It is 20 commits behind `main`. Decide with the user: rebase it, or drop it.

Larger work is in [NEXT-FEATURES.md](NEXT-FEATURES.md).

## To investigate

Known differences from Azure, with no fix started:

- A resolver's expression with an unknown name is saved, and fails when it is called.
  Azure refuses the save.
- An unknown fragment in a resolver's `http-response` is refused. Azure saves it, and the
  field fails at each call. `publish-event` there is not implemented.
- An expression saved as `rawxml` with `//` inside a `&quot;` string is accepted. Azure
  refuses it.
- `(int)c` on a character of a string fails. Azure gives the character's code.

Inferred, so record these before relying on them:

- Which plain letter a header gets for a character outside Latin-1. Only `Ġ` (sent as `G`),
  and `あ` and `€` (both sent as `?`), were recorded.

Not yet recorded: policy placement at workspace scope, which needs a tier with workspaces,
and what **Clone** copies in the portal. Both are under "To record next" in the capture notes.

## If you record from Azure

- Ask before you create anything in Azure or the cluster. Permission for the last round
  doesn't carry over. Prefix what you make with `sim-rec-`, delete it, and check it is gone.
- The service is only reachable through a relay pod in the AKS cluster. Don't start or stop
  the cluster, change the Azure Policy allowlist, or touch the seven original APIs.
- Put `System.Net.WebUtility.UrlEncode` around `context.LastError.Message` before you send
  it back in a header. Without it the probe itself caused false 500s.
- The last round's scripts and raw replies are in `.git/azure-recordings-2026-12-17/`, on
  this machine only. They hold real identifiers, and may hold keys, so never copy them into
  the repository. `rec13.json` there is a copy of `rec14.json`; the original was
  overwritten, but its results are in the fixtures.

## Working here

- Ask the user before merging. Merge by squash, with `--match-head-commit`.
- If signing or `git fetch` fails, 1Password is probably locked. Ask the user to unlock it,
  then try once more. Don't work around it.
- The user's own stack is the `apim-simulator` project on `http://localhost:8000`. Use
  `STACK_SLOT` for yours.
- `.claude/launch.json` is untracked. Leave it out of commits.
- Don't change the `aifoundry-simulator` repository.
