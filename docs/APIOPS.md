# Practice APIOps locally

Promote an HTTP API from a disposable source gateway to a separate target.
Extract its OpenAPI definition and authored policies, review a change in Git,
and publish the reviewed commit. Verify the live response and roll back.

[Microsoft Learn equivalent tutorial](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/devops/automated-api-deployments-apiops)

## Before you start

Run from the repository root in a fresh Bash shell. Check that Docker Compose
can reach a running Docker Engine and that the other tools are available.

```bash
docker compose version && docker info >/dev/null
command -v make && command -v jq && command -v lsof
curl --help all | grep -- --retry-all-errors
git --version && uv --version
```

The first build downloads images and dependencies. If you need to use public
base images, set the [public image overrides](CONTAINER-IMAGES.md#use-public-images-instead)
before launching the gateways.

Choose two unused stack slots. The example uses slot 7 for extraction and slot
8 for publishing. A slot adds 100 times its number to port 8000. Check the ports
and Compose project names before starting. Each `lsof` command should print
nothing, and neither project should appear in the Compose list. Change the
slot values if either check finds a conflict.

```bash
source_slot=7
target_slot=8
source_url="http://127.0.0.1:$((8000 + 100 * source_slot))"
target_url="http://127.0.0.1:$((8000 + 100 * target_slot))"
lsof -nP -iTCP:$((8000 + 100 * source_slot)) -sTCP:LISTEN
lsof -nP -iTCP:$((8000 + 100 * target_slot)) -sTCP:LISTEN
docker compose ls -a
```

## Start the gateways and prepare the source API

```bash
STACK_SLOT="$source_slot" make up-gateway
STACK_SLOT="$target_slot" make up-gateway
curl -fsS --retry 15 --retry-all-errors --retry-delay 1 "$source_url/apim/health"
curl -fsS --retry 15 --retry-all-errors --retry-delay 1 "$target_url/apim/health"
```

Both health requests should succeed. Create a temporary Git repository and
import the example API into the source gateway. It starts with one operation
that forwards to the bundled mock backend. This example uses the demo tenant
key. With signed credentials, use API read access to extract and plan and API
write access to apply.

```bash
repo="$(mktemp -d)"
git -C "$repo" init --initial-branch=main
git -C "$repo" config user.name 'Local tutorial'
git -C "$repo" config user.email tutorial@example.invalid
git -C "$repo" config commit.gpgsign false
unset APIM_BEARER_TOKEN
export APIM_CLIENT_ID=local-dev-client APIM_CLIENT_SECRET=local-dev-client-secret

cat > "$repo/source-openapi.json" <<'JSON'
{
  "openapi": "3.0.3",
  "info": {"title": "APIOps demo", "version": "1.0"},
  "servers": [{"url": "http://mock-backend:8080/api"}],
  "paths": {
    "/echo": {"get": {"operationId": "echo", "responses": {"200": {"description": "Echo"}}}}
  }
}
JSON

uv run apimsim --base-url "$source_url" import-openapi apiops-demo --file "$repo/source-openapi.json"

cat > "$repo/api-policy.xml" <<'XML'
<policies>
  <outbound>
    <base />
    <set-header name="X-APIOps-API" exists-action="override"><value>active</value></set-header>
  </outbound>
</policies>
XML

cat > "$repo/echo-policy.xml" <<'XML'
<policies>
  <outbound>
    <base />
    <set-header name="X-APIOps-Echo" exists-action="override"><value>baseline</value></set-header>
  </outbound>
</policies>
XML

uv run apimsim --base-url "$source_url" set-policy api apiops-demo --file "$repo/api-policy.xml"
uv run apimsim --base-url "$source_url" set-policy operation apiops-demo:echo --file "$repo/echo-policy.xml"
```

## Extract and publish a baseline

Extract the source API into a JSON file. The file contains an OpenAPI document
with a relative gateway path, the API policy, and the operation policies
keyed by OpenAPI operation ID. Inspect the artifact for secrets before
committing it. In this example the policies set response headers.

```bash
uv run apimsim --base-url "$source_url" extract-api apiops-demo > "$repo/api.json"
jq '.openapi' "$repo/api.json"
jq -r '.api_policy, .operation_policies.echo' "$repo/api.json"
git -C "$repo" add api.json
git -C "$repo" commit -m 'Record baseline API'
```

Plan against the target gateway. The target lacks `apiops-demo`, so supply
its upstream base URL with the mock backend's `/api` prefix. The plan
should show a new API with one operation.

```bash
export APIM_BASE_URL="$target_url"
upstream=http://mock-backend:8080/api
uv run apimsim plan-api apiops-demo --file "$repo/api.json" \
  --upstream-base-url "$upstream" > "$repo/baseline-plan.json"
jq -er '.diff' "$repo/baseline-plan.json"
```

Apply the baseline with the quoted ETag from the target's plan. The request
should return HTTP 200 and include `X-APIOps-Echo: baseline`.

```bash
etag="$(jq -er '.etag' "$repo/baseline-plan.json")"
uv run apimsim apply-api apiops-demo --file "$repo/api.json" \
  --upstream-base-url "$upstream" --if-match "$etag"
curl -fsS -D - -o /dev/null "$target_url/apiops-demo/echo"
```

## Review and record a change in Git

Add a health operation to the OpenAPI document and change the echo response
header in its operation policy.

```bash
git -C "$repo" switch -c api-change
jq '
  .openapi.paths["/health"] = {
    get: {operationId: "health", summary: "Health", parameters: [], responses: {"200": {description: "Healthy"}}}
  }
  | .operation_policies.echo |= sub(">baseline<"; ">published<")
' "$repo/api.json" > "$repo/proposed.json"
mv "$repo/proposed.json" "$repo/api.json"
git -C "$repo" diff --check
git -C "$repo" diff -- api.json
```

Confirm that the diff adds `GET /health` and updates the echo policy. For
team releases, run API tests and applicable contract and security checks in the
pull request. Use the merged commit after approval. In this disposable
repository, merge locally and export the release file from the commit.

```bash
git -C "$repo" add api.json
git -C "$repo" commit -m 'Add health and update the echo policy'
git -C "$repo" switch main
git -C "$repo" merge --ff-only api-change
release="$(git -C "$repo" rev-parse HEAD)"
git -C "$repo" show "$release:api.json" > "$repo/release.json"
printf 'Release commit %s\n' "$release"
```

## Preview and publish to the target

Use the release file for both commands. The target validates the definition
and policies together. Leave the upstream override out to use the backend
already configured on the target API.

```bash
uv run apimsim plan-api apiops-demo --file "$repo/release.json" > "$repo/plan.json"
jq -er '.diff' "$repo/plan.json"
```

Review the target diff, then apply the release file using the ETag from the
plan. The API definition and policies take effect together.

```bash
etag="$(jq -er '.etag' "$repo/plan.json")"
uv run apimsim apply-api apiops-demo --file "$repo/release.json" --if-match "$etag"
```

HTTP 412 means the target API changed after you planned. Review the new
target state and diff before retrying. Run one publisher at a time for each
target. When promoting the same commit to another target, obtain a plan and
ETag from that target.

## Verify the deployment

Compare the deployed definition and policies with the release file. Check
that the health operation works and that both policies run on the echo
request.

```bash
uv run apimsim extract-api apiops-demo | jq -S . > "$repo/deployed.json"
jq -S . "$repo/release.json" > "$repo/expected.json"
diff -u "$repo/expected.json" "$repo/deployed.json"
curl -fsS -D - -o /dev/null "$target_url/apiops-demo/echo"
curl -fsS "$target_url/apiops-demo/health"
```

`diff` should print nothing. Echo should return `X-APIOps-API: active` and
`X-APIOps-Echo: published`. Health should return HTTP 200. Record the release
commit with your test results. If someone makes an approved emergency change
on a gateway, extract the updated artifact and review it in Git.

## Roll back

Revert the release commit and use the same preview and publish sequence.
For a team release, review and approve the revert before publishing it.

```bash
git -C "$repo" revert --no-edit "$release"
git -C "$repo" show HEAD:api.json > "$repo/rollback.json"
uv run apimsim plan-api apiops-demo --file "$repo/rollback.json" > "$repo/rollback-plan.json"
jq -er '.diff' "$repo/rollback-plan.json"
```

The rollback diff should remove the health operation and restore the echo
policy. Apply it and check the response again. Echo should return
`X-APIOps-Echo: baseline`, and health should return HTTP 404.

```bash
etag="$(jq -er '.etag' "$repo/rollback-plan.json")"
uv run apimsim apply-api apiops-demo --file "$repo/rollback.json" --if-match "$etag"
curl -fsS -D - -o /dev/null "$target_url/apiops-demo/echo"
curl -sS -o /dev/null -w '%{http_code}\n' "$target_url/apiops-demo/health"
```

## Clean up

Remove the two disposable Compose projects. Keep the temporary repository at
`$repo` if you want the Git history and deployment plans.

```bash
for slot in "$source_slot" "$target_slot"; do
  APIM_GATEWAY_PORT=$((8000 + 100 * slot)) docker compose \
    --project-name "apim-simulator-core-s$slot" -f compose.yml -f compose.public.yml down
done
```

## Prepare other targets

When you promote an individual API, the target supplies its own
shared policies, products, subscriptions, policy fragments, named values, and
backends. For a protected API, create the target API with its intended product
membership before promoting the artifact. Check the target plan for changes
the OpenAPI importer makes to the definition. An operation absent from the
artifact is removed from the target API. A
`null` API policy or missing operation policy removes the authored policy at
that scope. See [API artifact promotion](FIDELITY-CONTRACTS.md#api-artifact-promotion)
for the supported OpenAPI subset.

## Promote a product and its APIs

Start two gateways with separate state. On the source, choose a product with
HTTP APIs linked at API scope. Use service-wide read access to extract and
plan, and service-wide write access to apply. The demo local client has both
permissions on the tutorial stacks.

Set `source_url` and `target_url` to the gateway addresses, and set
`product_id` to the source product ID. Run from the simulator repository.
Extract the product, check its API links and dependency names, and review
the JSON in Git.

```bash
uv run apimsim --base-url "$source_url" extract-product "$product_id" > product.json
jq '{apis: (.apis | keys), backends, named_values}' product.json
```

Prepare a separate override file for the destination. Use `api_upstreams`
for direct upstream URLs on APIs that have no named backend. Use `backends`
for the URLs of named backend resources. In `named_values`, key each override
by the named-value resource ID. Use only IDs from the artifact. Keep the
override file outside Git, especially when it contains secret values.

```bash
overrides="$(mktemp)"
cat > "$overrides" <<'JSON'
{
  "api_upstreams": {"billing": "http://mock-backend:8080/billing"},
  "backends": {"catalog": "http://mock-backend:8080/catalog"},
  "named_values": {"shop-label": "local-target"}
}
JSON
```

Replace the sample entries with the IDs and values for your destination.
Supply a URL for each new direct API and an override for each referenced
backend or named value missing from the target. Omit entries you want to
take from the target's existing configuration. A backend URL override
updates the shared backend resource. Configure backend pools on the target.
Named values set through `APIM_NAMED_VALUE_*` on the destination take
precedence over stored values.

Plan with the reviewed artifact and the destination overrides. Check the
diff and the IDs listed under `overrides`.

```bash
uv run apimsim --base-url "$target_url" plan-product "$product_id" \
  --file product.json --overrides "$overrides" > product-plan.json
jq -r '.diff' product-plan.json
jq '.overrides' product-plan.json
```

Use the same files and the ETag from the plan to publish the product and its
member APIs together. If apply returns HTTP 412, review a new plan against
the current target.

```bash
etag="$(jq -er '.etag' product-plan.json)"
uv run apimsim --base-url "$target_url" apply-product "$product_id" \
  --file product.json --overrides "$overrides" --if-match "$etag"
uv run apimsim --base-url "$target_url" extract-product "$product_id" > deployed-product.json
```

Compare the deployed definition with the reviewed artifact. Call the member
APIs to check that they reach the destination backends and that the policies
use the destination named values. For a protected product, use a subscription
issued on the destination. The artifact carries the subscription requirement
and the API links. Subscriptions, keys, groups, and tags are managed per stack.

Product promotion supports API-level membership. Keep the currently linked
APIs in the artifact and manage intentional unlinking separately. Inline
policy fragments in the authored policies before extracting a product bundle.
[Product artifact promotion contract](FIDELITY-CONTRACTS.md#product-artifact-promotion)

## Promote a service

Start two gateways with separate state. Use a source with API-authored
configuration and a destination you can update. Use service-wide read
access to extract and plan, and service-wide write access to apply.

Set `source_url` and `target_url` to the gateway addresses. Run from the
simulator repository with `uv` and `jq` available. Extract the source into
a file you can review in Git.

```bash
uv run apimsim --base-url "$source_url" extract-service > service.json
jq '{products: (.products | keys), apis: (.apis | keys), policy_fragments: (.policy_fragments | keys), backends, named_values}' service.json
```

Each API appears once, with all its product links. The artifact also
includes the gateway policy, product and API policies, operation policies,
and the XML for shared fragments. Keep the fragment definitions with the
policies that reference them.

Prepare a separate override file for the destination, using the same
`api_upstreams`, `backends`, and `named_values` maps as the
[product workflow](#promote-a-product-and-its-apis). Supply URLs for new
direct APIs and values for missing dependencies, including those used by
fragments. Keep the override file outside Git. Set `overrides` to its path.

```bash
uv run apimsim --base-url "$target_url" plan-service \
  --file service.json --overrides "$overrides" > service-plan.json
jq -r '.diff' service-plan.json
jq '.overrides' service-plan.json
```

Review the diff and the override IDs. Apply with the same files and the
ETag from the plan. If apply returns HTTP 412, generate and review a new plan.

```bash
etag="$(jq -er '.etag' service-plan.json)"
uv run apimsim --base-url "$target_url" apply-service \
  --file service.json --overrides "$overrides" --if-match "$etag"
uv run apimsim --base-url "$target_url" extract-service > deployed-service.json
```

Check the deployed product links and fragments. Call the member APIs with
the destination's subscriptions and confirm that they reach the expected
backends and run the shared policies.

The service artifact updates the gateway policy and creates or updates
the listed APIs, products, and fragments. Resources that exist only on the
destination stay there. Subscription keys, users, and infrastructure settings
are managed per stack.
[Service artifact promotion contract](FIDELITY-CONTRACTS.md#service-artifact-promotion)

## Check drift and prune removed resources

Use the desired `service.json` from Git and the override file for the
destination. A service plan reports the APIs, products, and fragments that
need creation or an update, plus resources specific to the target. It also
reports changes to gateway policy, API ordering, and supplied overrides.
The plan identifies overrides by resource ID.

To preview deletions, use the Git commit last deployed to this destination
as the baseline. Set `previous_commit` to its commit ID. Extract the service
artifact from that commit to a temporary file.

```bash
baseline="$(mktemp)"
git show "${previous_commit}:service.json" > "$baseline"
uv run apimsim --base-url "$target_url" plan-service \
  --file service.json --overrides "$overrides" --baseline "$baseline" > service-plan.json
jq '{drift, reconciliation, deletions, unlinks}' service-plan.json
```

Use `reconciliation` to tell where a change came from. `git_only` means only
the desired artifact differs from the baseline. `live_only` means only the
destination differs, including resources added there. `matching` means both
sides made the same change. Review `conflicts` when both sides changed the
same resource in different ways.

`deletions` lists resources present in the baseline and live target that are
absent from the desired artifact. `unlinks` lists removed API-to-product
links with the same baseline requirement. To apply these removals, request
a prune plan and review its diff.

```bash
uv run apimsim --base-url "$target_url" plan-service --prune \
  --file service.json --overrides "$overrides" --baseline "$baseline" > prune-plan.json
jq '{deletions, unlinks}' prune-plan.json
jq -r '.diff' prune-plan.json
```

Apply with `--prune`, the same inputs, and the ETag from the prune plan.
If you get HTTP 412, make and review a fresh prune plan.

```bash
etag="$(jq -er '.etag' prune-plan.json)"
uv run apimsim --base-url "$target_url" apply-service --prune \
  --file service.json --overrides "$overrides" --baseline "$baseline" --if-match "$etag"
```

Prune covers APIs, products, policy fragments, and API-to-product links. A
protected API needs another subscription-enforcing product if you unlink its
last protected product. The gateway checks references and governance locks
before applying changes. Resolve a blocking dependency on the destination,
then plan again. The OpenAPI definition controls operation updates within a
retained API.

## Apply reviewed Git inputs

With `--git-ref`, `--file` is a path from the repository root. With
`--baseline-ref`, the CLI reads the same path from the previous deployment
commit. Pass `--baseline` as well if the previous artifact used a different
path.

```bash
uv run apimsim --base-url "$target_url" plan-service --reviewed \
  --file service.json --git-ref HEAD --baseline-ref "$previous_commit" \
  --overrides "$overrides" > service-plan.json
jq '.inputs' service-plan.json
```

`inputs` shows the resolved commits. With `--reviewed`, the plan ETag also
binds the desired artifact, baseline, and overrides. Review the plan and use
the recorded commits to apply it.

```bash
release_commit="$(jq -er '.inputs.artifact.commit' service-plan.json)"
baseline_commit="$(jq -er '.inputs.baseline.commit' service-plan.json)"
etag="$(jq -er '.etag' service-plan.json)"
uv run apimsim --base-url "$target_url" apply-service --reviewed \
  --file service.json --git-ref "$release_commit" --baseline-ref "$baseline_commit" \
  --overrides "$overrides" --if-match "$etag" --receipt deployment-receipt.json
```

Make a fresh plan if the destination or any reviewed input changes.

The optional receipt records the destination, apply time, artifact digests,
Git commits, apply mode, and resulting ETag. Choose a new receipt path for each
deployment. Keep the override file with your stack configuration. If the CLI
reports that apply succeeded but receipt creation failed, inspect the target
before attempting another apply.

## Verify a deployment

Run `verify-service` against the destination with the same Git artifact and
overrides you deployed. The command prints the plan with `in_sync` and exits
zero when no changes are needed. Exit code 1 signals drift or a failed
verification, and exit code 2 signals a transport failure.

```bash
uv run apimsim --base-url "$target_url" verify-service \
  --file service.json --git-ref "$release_commit" --overrides "$overrides"
```

To check for pending deletions or unlinks after a prune, include `--prune`
and the same baseline. Target-only resources are compatible with an in-sync
result. Call the member APIs separately to verify runtime responses.

## Run the Azure workflow

Use the Microsoft APIOps CLI and a nonproduction Azure API Management instance
for the Azure scenario, including service-wide artifacts, environment
overrides, and a pipeline with workload identity and deployment approvals.
[Microsoft Learn APIOps setup guide](https://learn.microsoft.com/en-us/azure/api-management/how-to-manage-apiops-cli)
