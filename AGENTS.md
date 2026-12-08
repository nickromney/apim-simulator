# Repository Guidelines

- For system design or agent-operated workflows, read [the operating model](docs/AGENT-SYSTEM.md); it maps authorities, state, control, and verification.

Use this file for durable, concise guidance for coding agents in this repository.

- Treat tutorial outcomes as local simulation requirements; use local UI/API clients such as Bruno without emulating Azure CLI or writing editor extensions.
- Write user-facing docs around what the reader can do and what result to expect. Put prerequisite checks before dependent commands. Keep implementation history and validation reports in maintainer docs.
- In docs and UI text, write local addresses with their scheme: `http://localhost:8000`, not `localhost:8000`.
- Before changing code, read `README.md` and the nearest package/build manifest for the commands and constraints that apply.
- For expression-cache, route-matching, or gateway-benchmark changes,
  read [the agent notes](docs/GATEWAY-OPTIMIZATION-LEARNINGS.md).
- Run Python tests and lint with `uv run --extra dev`; do not invoke `.venv/bin/python` directly.
- `make lint` runs `make typecheck` (ty) and `app/` must stay at zero diagnostics; fix the type, and give any `# ty: ignore[rule]` a reason on the same line.
- Authorize management API IDs from the decoded ASGI path or matched route parameters. URL parsing can reinterpret characters in an ID.
- Add a policy element as a row in `app/policy_catalogue.py` plus its parser; sections, aliases, once-per-section, on-error status and the backend attribute are read from the row.
- A policy element's accepted scopes go in its catalogue row's `scopes`; management saves enforce them.
- Add a `listTrace` entry as a builder in `app/trace_entries.py`, with wording seen on a live service; a policy without one adds no entry.
- To compare with a live APIM, run `make -C examples/apim-policies live` (see its README) and record what Azure did in `tests/test_live_apim_differences.py`.
- Error status, body and `context.LastError` are held to `tests/fixtures/azure_capture`. A policy that fails raises; the caller gets the generic 500 and the cause goes to `LastError` and the log, unless the detail says `unsupported`.
- Add an expression helper as a row in the tables at the end of `app/apim_expr_runtime.py`; the allowed names and the evaluation environment are read from them. Keep request access out of `app/apim_expr_translate.py`.
- Add a field that names another resource to `app/config_references.py`; load validation, workspace isolation of policies and management delete checks read that walk.
- Keep new example lifecycle commands in `examples/<name>/Makefile`; the root lists entrypoints and delegates repo-wide validation.
- Add a root compose stack as a row in the root Makefile's `STACKS` table; it generates `up-`, `logs-` and `compose-config-<name>` and their help lines.
- When forwarding a transformed body or assembling a callout/resolver request, let HTTPX recalculate Content-Length; do not copy the incoming length.
- Trace serialization must preserve request and callout bodies; enabling tracing must not change policy results.
- When patching `app/policy.py` or a module it re-exports, include its containing policy/helper context; repeated `PolicyRequest` constructors have different variable-sharing semantics.
- Keep example XML in Microsoft's documented element order; the local parser can accept orders Azure rejects.
- Parse policy and fragment XML with `app.policy_rawxml.parse_policy_xml`, not `ElementTree.fromstring`: Terraform `xml_content` arrives as `rawxml` with unescaped `&&`, `<` and quotes inside expressions.
- Keep the `uv` and `deps` stages of every uv-based example Dockerfile identical to the root `Dockerfile`, so all Python images share one venv layer; `tests/test_container_hardening.py` enforces it. Copy runtime files without `--chown` and compile bytecode serially with hash invalidation.
- Pin every external image as `tag@sha256:<digest>`, one digest per tag across the repo, and only adopt releases at least 7 days old; `tests/test_version_pins.py` enforces the pins.
- Verify Docker smoke through published localhost ports; in-container checks can miss inaccessible host ports.
- To prove gateway, policy or management behaviour on a running stack, use `skills/verify-apim-simulator/SKILL.md` (slot-7 compose project, recorded requests, `--execute` interface; `make verify` runs the full proven cycle).
- Public examples, reports, and docs must use placeholders or environment inputs for real deployment identifiers, including storage accounts, subscriptions, resource names, endpoints, and private IPs.
- Validate locally, not in GitHub CI: `make local-ci` (the lefthook pre-push gate) must pass on the commit being pushed. A lefthook `(skip)` on pre-push is a gate failure to investigate.
- Add confirmed project-specific commands, conventions, and constraints here when they become durable.

## Codex workflow

- Keep this file short, concrete, and repo-specific. Capture layout, commands, conventions, constraints, and done criteria; move repeatable procedures to scoped skills/docs.
- For each task, state the goal, relevant context/files, constraints, and verification criteria. Plan complex or ambiguous work before editing.
- Keep one thread per coherent outcome. Read only relevant files; delegate bounded exploration/tests when useful, and use worktrees for parallel work.
- Verify changes with focused tests and applicable lint, formatting, type checks, builds, and diff review; report checks run or skipped.
- Prefer least-privilege permissions and dry-runs. Add MCP/tools only when they remove a real repeated loop.
- Use background or scheduled work for long-running or recurring tasks instead of continuous polling.
- After a repeated mistake or correction, update this file with the smallest actionable rule that would prevent it.

Reference: [Codex best practices](https://learn.chatgpt.com/guides/best-practices)
