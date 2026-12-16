# Import and compatibility

Bring an API or a Terraform/OpenTofu plan into a running simulator, and check
what the simulator can and cannot take from it. Run commands from the
repository root. The import commands need a running simulator (`make up`) and
[uv](https://docs.astral.sh/uv/); the compatibility report needs neither.

## Import an OpenAPI document

Import a local or remote OpenAPI document directly into a running simulator:

```bash
OPENAPI_SOURCE=examples/mock-backend/openapi.json \
APIM_API_ID=tutorial-api \
APIM_API_NAME="Tutorial API" \
APIM_API_PATH=tutorial-api \
uv run --project . python scripts/import_openapi.py
```

The API then appears in **Manage APIs** at
<http://localhost:8000/apim/console/>. Which OpenAPI constructs import, and which
are rejected, is in the
[OpenAPI import contract](FIDELITY-CONTRACTS.md#openapi-import--verified-subset).
The [Get Started tutorials](tutorials/apim-get-started/README.md) import an API
step by step, and `uv run apimsim import-openapi` does the same from the
[management CLI](MANAGEMENT-API.md#the-apimsim-command-line).

## Import a Terraform or OpenTofu plan

Import a [`tofu show -json`](https://opentofu.org/docs/cli/commands/show/)
payload into a running simulator:

```bash
make up
TOFU_SHOW=/path/to/tofu-show.json make import-tofu
```

Run the static compatibility report without starting the gateway:

```bash
TOFU_SHOW=/path/to/tofu-show.json make compat-report
```

The report lists any `azurerm_api_management_*` resource type the importer does
not handle, so nothing is dropped silently. The
[capability matrix](CAPABILITY-MATRIX.md) says per feature what the simulator
supports and which Terraform resource carries it.

Policies from `xml_content` may keep raw, unescaped expressions such as
`@(a != null && b)`, because the azurerm provider sends them to Azure in
`rawxml` format; the simulator accepts them the same way.

## Run the compatibility harness

Run the curated APIM sample compatibility harness:

```bash
make compat
```

It checks the Azure-Samples/APIM fixtures, each documented as supported,
adapted or unsupported. [Scope](SCOPE.md) lists what remains out of reach.

## Named values

Key Vault-backed named values are local-first. Provide local overrides with
environment variables in the form `APIM_NAMED_VALUE_<NAME>`.

## Validate tokens against a local OIDC provider

To validate tokens from a `validate-azure-ad-token` policy against a local OIDC
provider instead of Microsoft Entra, set `entra_authority` in the gateway config
(for example `"http://keycloak:8080/realms"`). Keys are then discovered at
`{entra_authority}/{tenant-id}/v2.0/.well-known/openid-configuration`.
