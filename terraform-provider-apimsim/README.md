# Terraform provider for the APIM simulator (prototype)

Manage a running simulator with Terraform or OpenTofu: its APIs and what
surrounds them, from products and subscriptions to backends (single or pool, with
credentials), policies at every scope, loggers and workspaces.
Plans show drift when someone changes the simulator through the console or
the management API, and `terraform destroy` removes what the configuration
created.

This is a prototype. It is not published to a registry; you build it from this
checkout and point Terraform at the build.

## Before you start

You need:

- Go 1.27 or later (`go version`)
- Terraform or OpenTofu (`terraform version` or `tofu version`)
- `uv`, to run the simulator for the acceptance tests

## Try the example

Start a simulator from a config file. The provider manages API-authored
configs only, so a simulator started from environment variables alone (which
builds a legacy route config) refuses API changes.

```bash
make build
```

```bash
make example-plan
```

`example-plan` writes `bin/dev.tfrc`, a CLI config with a `dev_overrides`
entry for this build, and runs `terraform plan` on
[examples/main.tf](examples/main.tf). Expected result: a warning that provider
development overrides are in effect, then `Plan: 6 to add`. The plan needs no
running simulator; an apply does.

To apply, start a simulator on port 8000 and use the same CLI config:

```bash
TF_CLI_CONFIG_FILE="$PWD/bin/dev.tfrc" terraform -chdir=examples apply
```

OpenTofu reads the same file: replace `terraform` with `tofu`.

## Configure the provider

| Attribute | Environment variable | Default |
| --- | --- | --- |
| `endpoint` | `APIMSIM_ENDPOINT` | `http://localhost:8000` |
| `client_id` | `APIMSIM_CLIENT_ID` | none |
| `client_secret` (sensitive) | `APIMSIM_CLIENT_SECRET` | none |
| `token` (sensitive) | `APIMSIM_TOKEN` | none |

The management API needs `Authorization: Bearer <token>`. Give the provider a
client and it does the rest: it posts to `{endpoint}/apim/oauth2/v2.0/token`
when it first needs a token, caches it, renews it shortly before it expires,
and renews and retries once if the simulator answers 401 (for example after a
restart, which ends every token). Enable the client in the simulator's config:

```json
{"control_plane": {"enabled": true, "local_clients": {"terraform": {"secret": "<secret>", "roles": ["contributor"]}}}}
```

```hcl
provider "apimsim" {
  endpoint      = "http://localhost:8000"
  client_id     = "terraform"
  client_secret = var.apimsim_client_secret
}
```

Rules:

- Set `client_id` and `client_secret` together.
- Set either `token` or the client pair, not both. A `token` is not renewed:
  once it expires or the simulator restarts, requests fail with a 401.
- All four attributes must be known at plan time.
- A 404 from the token endpoint means the simulator has no local clients (or
  the endpoint is wrong). The provider reports that as an error; it is never
  treated as a missing resource.
- The provider refuses HTTP redirects to another host or scheme, so
  credentials are only ever sent to `endpoint`.
- Errors never include the client secret or a token.

## Resources

| Resource | Import ID |
| --- | --- |
| `apimsim_product` | `{product_id}` |
| `apimsim_api` | `{api_id}` |
| `apimsim_api_operation` | `{api_id}/{operation_id}` |
| `apimsim_api_policy` | `{api_id}` |
| `apimsim_policy` | `{scope_type}/{scope_name}` |
| `apimsim_backend` | `{backend_id}` |
| `apimsim_named_value` | `{named_value_id}` |
| `apimsim_tag` | `{tag_id}` |
| `apimsim_policy_fragment` | `{fragment_id}` |
| `apimsim_product_api` | `{product_id}/{api_id}` |
| `apimsim_subscription` | `{subscription_id}` |
| `apimsim_api_version_set` | `{version_set_id}` |
| `apimsim_group` | `{group_id}` |
| `apimsim_user` | `{user_id}` |
| `apimsim_logger` | `{logger_id}` |
| `apimsim_diagnostic` | `{diagnostic_id}` |
| `apimsim_global_schema` | `{schema_id}` |
| `apimsim_workspace` | `{workspace_id}` |
| `apimsim_workspace_gateway` | `{gateway_id}` |

```bash
terraform import apimsim_api_operation.get_item echo/get-item
```

Secrets (`apimsim_backend.basic_password`, `authorization_parameter` and the
values of `header_credentials` and `query_credentials`;
`apimsim_named_value.value` when `secret = true`) come back masked. Terraform
keeps the configured value, so it cannot see a secret changed outside
Terraform, and an import leaves it empty (a credentials map keeps its names,
with empty values). The names in `header_credentials` and `query_credentials`
are not secret, so a name added or removed outside Terraform shows in the plan.

Subscription keys are different: the simulator returns them, so
`primary_key` and `secondary_key` are sensitive values it generates when you
leave them out, and a key rotated outside Terraform shows up in state.

Link an API to a product with either `products` on `apimsim_api` or
`apimsim_product_api`, not both. Left out, `products` keeps whatever links the
simulator holds; set it to `[]` to remove them all.

Some lists are filled in by the simulator when you leave them out:
`apimsim_api.products`, `apimsim_workspace.gateways` and
`apimsim_workspace_gateway.host_names`. As with any optional and computed
attribute, removing one from configuration keeps its last value rather than
resetting it. `host_names` cannot be empty, because the simulator would
replace `[]` with a derived host name.

## Backends and policies for AI workloads

Declare a backend only when a variable asks for it. With `count`, a project
that leaves `content_safety` null gets no backend, and one that sets it gets
one; remove the value and the next apply deletes the backend.

```hcl
variable "content_safety" {
  type    = object({ url = string, key = string })
  default = null
}

resource "apimsim_backend" "content_safety" {
  count      = var.content_safety == null ? 0 : 1
  backend_id = "content-safety"
  url        = var.content_safety.url
  header_credentials = {
    "ocp-apim-subscription-key" = var.content_safety.key
  }
}

resource "apimsim_policy" "gateway" {
  scope_type = "gateway"
  scope_name = "global"
  xml        = file("${path.module}/global-policy.xml")
}
```

`apimsim_backend` also takes `query_credentials`, `authorization_scheme` with
`authorization_parameter`, `managed_identity_resource` (with
`auth_type = "managed_identity"`), and for `type = "pool"` a `pool` list of
`{ backend_id, weight, priority }` plus an optional `circuit_breaker` object.

`apimsim_policy` sets the policy document at `gateway`, `product`,
`operation` (`scope_name = "{api_id}:{operation_id}"`), `api` or `workspace`
scope. At `gateway` scope any non-empty `scope_name` works; use `global`.
Destroying a policy removes it, so its scope only inherits. For the gateway
that means the simulator serves its built-in default global policy again.
`apimsim_api_policy` still manages API scope; use one of the two for an API,
not both.

## Known gaps

- **Loggers and diagnostics are partly managed.** `apimsim_logger` leaves out
  the Application Insights and Event Hubs settings, and `apimsim_diagnostic`
  leaves out the per-message settings (`frontend_request` and the like) and
  API-scope diagnostics. They need nested blocks, which the flat model does
  not map yet.
- **Workspace policy fragments are not managed.** A workspace GET does not
  return `policy_fragments`, so the provider could not detect drift in them.
- **A backend's `session_affinity` is not exposed.** A PUT from this provider
  resets it, so do not manage a pool backend with session affinity here.
- **A simulator started without `APIM_CONFIG_PATH` refuses API changes.** It
  routes `/api` with a legacy route built from environment variables. Start
  it from a config file, as `make testacc` does.

Behaviour the simulator keeps by design is listed in `KNOWN_GAPS` in
[tests/test_management_round_trip.py](../tests/test_management_round_trip.py).

## Develop

```bash
make check
```

Runs `gofmt`, `go vet` and the unit tests.

```bash
make testacc
```

Starts a throwaway simulator on a free port, runs the acceptance tests against
it with a real `terraform` binary, then stops it. Every apply step is followed
by a refresh and a plan that must be empty, which is the drift check.

### Adding a resource

A resource is a model struct plus a `spec` entry in
[internal/provider/resources.go](internal/provider/resources.go). Struct tags
say where each field goes:

```go
type tagModel struct {
    ID          types.String `tfsdk:"id"`                          // path params joined by "/"
    TagID       types.String `tfsdk:"tag_id" apim:"path"`          // URL segment
    DisplayName types.String `tfsdk:"display_name"`                // PUT body and GET
    ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"` // GET only
}
```

The `spec` gives the URL template (`tags/{tag_id}`), the docs and the schema of
the body attributes. The `id` attribute and the path-parameter attributes are
added for you, and `TestEveryResourceSchemaMatchesItsModel` fails if the schema
and the model disagree. Give every attribute the server defaults the same
default in the schema, so removing it from configuration resets it. Where the
server nests what the model keeps flat, give the spec a `decode` function,
as `apimsim_subscription` does for its keys.
