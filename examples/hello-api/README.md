# Hello API Example

This is the smallest checked-in backend scaffold for creating a brand-new API
behind APIM in this repository.

It mirrors the copy-paste recipe in
[`docs/APIM-STARTER-RECIPE.md`](../../docs/APIM-STARTER-RECIPE.md), but with
real files you can run immediately.

## Files

- [`main.py`](main.py): minimal FastAPI backend with shared OTEL wiring
- [`Dockerfile`](Dockerfile): container build matching the repo's Python service pattern
- [`apim.anonymous.json`](apim.anonymous.json): anonymous APIM config
- [`apim.subscription.json`](apim.subscription.json): subscription-protected APIM config
- [`apim.oidc.jwt-only.json`](apim.oidc.jwt-only.json): JWT-only APIM config
- [`apim.oidc.subscription.json`](apim.oidc.subscription.json): subscription plus JWT APIM config

## Fastest Path

Anonymous:

```bash
make up-hello
make smoke-hello
```

Subscription-protected:

```bash
make up-hello-subscription
SMOKE_HELLO_MODE=subscription make smoke-hello
```

JWT-only:

```bash
make up-hello-oidc
SMOKE_HELLO_MODE=oidc-jwt make smoke-hello
```

Subscription plus JWT:

```bash
make up-hello-oidc-subscription
SMOKE_HELLO_MODE=oidc-subscription make smoke-hello
```

OTEL:

```bash
make up-hello-otel
make smoke-hello
make verify-hello-otel
```

## URLs

- Gateway: `http://localhost:8000`
- Grafana, when OTEL is enabled: [https://lgtm.apim.127.0.0.1.sslip.io:8443](https://lgtm.apim.127.0.0.1.sslip.io:8443)

These starter configs keep management off by default. If you want
`/apim/management/*` or the operator console, add `control_plane` with
`local_clients` to the APIM config first:

```json
"control_plane": {
  "enabled": true,
  "local_clients": {
    "local-dev-client": {
      "secret": "local-dev-client-secret",
      "roles": ["contributor"]
    }
  }
}
```

A client then requests a token with a form-encoded POST to
`/apim/oauth2/v2.0/token` (`grant_type=client_credentials`, `client_id`,
`client_secret`) and sends the `access_token` as `Authorization: Bearer <token>`
on every management call.

## Read Next

- Starter recipe: [`docs/APIM-STARTER-RECIPE.md`](../../docs/APIM-STARTER-RECIPE.md)
- Training guide: [`docs/APIM-TRAINING-GUIDE.md`](../../docs/APIM-TRAINING-GUIDE.md)
