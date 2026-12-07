# Prompt: make bearer tokens the default management sign-in

Paste everything below the line into a new agent session at the root of this repository.

---

Make a signed bearer token the default way to call this simulator's management API, and
make tenant keys an opt-in mode labelled as retired. Start from `main`, on a new branch,
once the pull request that added this file has merged. Read `AGENTS.md` first.

## Why

Our tenant key (`X-Apim-Tenant-Key`) is modelled on Azure API Management's tenant access
keys, which belong to the direct management API. Microsoft
[retired that API on 15 March 2025](https://learn.microsoft.com/en-us/azure/api-management/breaking-changes/direct-management-api-retirement-march-2025)
and says to use the Azure Resource Manager REST API instead, which is normally called
with an Entra ID bearer token. Someone learning from our default stack in December 2026
learns a retired pattern. The header was never Azure's either: Azure signs a token with
the key rather than sending it.

## What exists now

- **Token checking works.** `app/control_plane.py` verifies an HS256 bearer token:
  issuer, audience, expiry, roles and per-API grants. The signing key comes from the
  environment variable named by `control_plane.signing_key_env` and must be at least 32
  bytes. A token with the `contributor` role has every management permission.
- **It is off by default.** `control_plane.enabled` is `false` and
  `control_plane.allow_legacy_tenant_keys` is `true`. `examples/basic.json`, the default
  stack, sets `tenant_access` and no `control_plane`.
- **Where the choice is made:** `require_tenant_access` in `app/security.py`.
- **The console** (`ui/src/App.tsx`) has both modes. **Connect to simulator** and **Load
  Local Demo** use the tenant key.
- **The portal editor** (`app/portal_customization.py`) has only a **Tenant key** box.
  The gateway would accept a bearer token there.
- **`apimsim`** (`app/cli.py`) has `--bearer-token` / `APIM_BEARER_TOKEN`.
- **The Terraform provider** (`terraform-provider-apimsim/`) sends only the tenant key.
- **`examples/apim-security/`** is the one stack that already refuses tenant keys.
- **Nothing hands a local user a token.** That is the main missing piece.

About 170 files mention tenant keys. The largest groups are `tests/` (57),
`docs/tutorials/` (22) and `examples/apim-tutorials/` (11).

## Decide first: where a local user gets a token

Settle this with the user before writing code. The recommendation is a small local token
endpoint that stands in for Entra ID's client-credentials flow:

- It is available only when a config turns it on. The default demo stack does.
- It takes a demo client ID and secret published in this repository, as the demo tenant
  key is today, and returns a short-lived token signed with the control-plane key.
- The console, the portal editor, `apimsim`, scripts and plain `curl` all use it, so a
  reader learns "get a token, then call the API", which is what they will do in Azure.

Do not commit a long-lived token, make the endpoint issue tokens without a credential,
or sign tokens in the browser.

## The work, in order

Each step should be one commit that passes `make local-ci`.

1. **Default stack.** Build the token source. Turn on `control_plane` in
   `examples/basic.json`. Give the compose stack a demo signing key that can be replaced
   from the environment.
2. **Clients.** Move the console's one-click connect, the portal editor, `apimsim` and
   the Terraform provider to bearer tokens. **Connect to simulator** must stay one click,
   a reload must still reconnect, and a token that expires mid-session must be renewed
   without losing unsaved edits. Keep credentials and tokens out of browser storage.
3. **Tenant keys opt-in.** Change `allow_legacy_tenant_keys` to `false` by default. Where
   tenant keys still show, in the console, CLI help and docs, say "Retired by Azure in
   March 2025". Keep the `X-Apim-Tenant-Key` name for configs that opt in.
4. **Examples, tutorials and tests.** Move them to tokens. Use one shared helper per
   language to get a token rather than repeating the request. Regenerate the walkthroughs
   with `scripts/generate_walkthroughs.sh`; do not edit their output by hand.

## Watch for

- **An existing config with only `tenant_access`.** After step 3 it would lose management
  access. Stop at load with a message naming the setting to change; do not fail later
  with a bare 403.
- **`tenant_access.enabled: false` with keys still present.** When `control_plane` is
  enabled and tenant keys are allowed, `require_tenant_access` accepts those keys without
  checking `enabled`. Confirm with a failing test, then fix it.
- **Config recovery.** `app/security_recovery.py` treats turning tenant keys back on as a
  weakening and compares `control_plane` settings. Changing defaults must not block
  restoring an older backup without a clear reason.
- **The Tenant Access resource is a separate matter.** The management resource and the
  Terraform `azurerm_api_management.tenant_access` mapping may stay: they describe an
  Azure resource. Check that Azure still has it before removing anything.
- **`/apim/reload`, tracing and replay** need the `operate` and `debug` permissions. Check
  each client's token has the role it needs, and no more.
- **The admin token** (`x-apim-admin-token`) is accepted in the same branch as tenant
  keys. Decide what happens to it and say so; do not drop it by accident.
- **Subscription keys are not part of this.** They are how Azure callers reach APIs today.

## Done when

- On a fresh clone, `make up-ui` then **Connect to simulator** works in one click with a
  bearer token, and `docs/GETTING-STARTED.md` works as written without a tenant key.
- The default stack refuses `X-Apim-Tenant-Key`, and a test proves it.
- A config that opts in to tenant keys still works, and a test proves it.
- Missing, expired and wrongly scoped tokens give clear errors in the console, the portal
  editor and `apimsim`.
- No README, tutorial or example teaches tenant keys except where it explains the
  retired mode.
- `make local-ci` and `make verify` pass, and you have seen the console and portal editor
  connect in a browser, in light and dark.

## House rules worth repeating

- British spelling ("behaviour"). It is one person's project, not a community project.
- Keep pages compact: no heading or description that repeats the selected tab. Put it in
  hover text. Status must be readable without telling red from green.
- The console, portal and portal editor share one header. `tests/test_site_chrome.py`
  fails if they drift apart.
- Never bypass commit signing. If it fails, ask the user to unlock 1Password.
- Delete this file in the final commit.
