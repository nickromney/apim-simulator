# Put your own API behind the gateway

You have an HTTP service on your machine. By the end of this page the gateway forwards calls to it, asks callers for a subscription key, adds a header to each response, shows you a trace of a call, and comes back after a restart.

You need [uv](https://docs.astral.sh/uv/) and the default stack running, with or without sample data (`make up`). Run every command from the repository root. Check the stack:

```bash
curl -s http://localhost:8000/apim/startup
```

Expect `{"status":"started"}`. The commands use port 8000 and the default stack. If you started yours with a `STACK_SLOT`, change the port to match.

## 1. A service to follow along with

If you have no service, save this as `my_service.py`. It uses only the Python standard library:

```python
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"service": "my-api", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


HTTPServer(("0.0.0.0", 9100), Handler).serve_forever()
```

Run `python3 my_service.py` in a second terminal, then `curl -s http://localhost:9100/hello`. Expect `{"service": "my-api", "path": "/hello"}`.

## 2. Reach it from the gateway container

The gateway runs in a container, so `localhost` there is the container, not your machine. On Docker Desktop the name `host.docker.internal` points at your machine:

```bash
docker compose -f compose.yml -f compose.public.yml exec -T apim-simulator python -c \
  "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:9100/hello').read().decode())"
```

Expect the same JSON. If it fails:

- **Connection refused:** check that your service is running, and that it listens on `0.0.0.0` and not only on `127.0.0.1`. A firewall on your machine can also block the port.
- **The name does not resolve:** Docker Engine on Linux does not define `host.docker.internal`. Add it with an override file, then run the check again:

```bash
mkdir -p .run
printf 'services:\n  apim-simulator:\n    extra_hosts:\n      - "host.docker.internal:host-gateway"\n' > .run/host-gateway.yml
docker compose -f compose.yml -f compose.public.yml -f .run/host-gateway.yml up -d --no-deps --wait apim-simulator
```

Do this before you add your API, because it replaces the gateway container. `make up` does not use the override, so repeat the last command after each `make up`.

## 3. Add the API

A gateway API needs a path, a web service URL and at least one operation; without one every call is `404`.

**In the console.** Open <http://localhost:8000/apim/console/>; the top bar says **Connected**. Choose **APIs**, then **Add API**, then the **HTTP** option. Fill in **Name (resource ID)** `my-api`, **Display name** `My API`, **API URL suffix** `my-api` and **Web service URL** `http://host.docker.internal:9100`. Choose **Create API**; the page says `Saved API my-api.`. Choose **Add operation**, fill in **Operation ID** `hello`, **Display name** `Hello`, **URL template** `/hello` (the method stays **GET**) and choose **Create**. Expect `Saved operation hello.`.

**On the command line.** Both commands are what the console sends:

```bash
export APIM_CLIENT_ID=local-dev-client APIM_CLIENT_SECRET=local-dev-client-secret
mkdir -p .run
echo '{"name": "My API", "path": "my-api", "upstream_base_url": "http://host.docker.internal:9100"}' > .run/my-api.json
uv run apimsim put-api my-api --file .run/my-api.json

TOKEN=$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
curl -sS -X PUT http://localhost:8000/apim/management/apis/my-api/operations/hello \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Hello", "method": "GET", "url_template": "/hello"}' -o /dev/null -w "%{http_code}\n"
```

Expect the API JSON from `put-api` (`"path": "my-api"`, `"subscription_required": true`), then `200`.

## 4. Call it without a key

```bash
curl -i http://localhost:8000/my-api/hello
```

Expect `401 Unauthorized` with `Access denied due to missing subscription key.` The gateway answered and your service was not called: as on Azure, a new API requires a key. In the console, **Test** tab, **Send request** gives the same `401`.

## 5. Call it with a key

Create a subscription whose key opens only this API. The console lists subscriptions but does not create them:

```bash
curl -sS -X PUT http://localhost:8000/apim/management/subscriptions/my-api-key \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "My API key", "scope": "api", "api_id": "my-api", "primary_key": "my-api-demo-key"}' \
  -o /dev/null -w "%{http_code}\n"
curl -i -H "Ocp-Apim-Subscription-Key: my-api-demo-key" http://localhost:8000/my-api/hello
```

Expect `200`, then `200 OK` with `{"service": "my-api", "path": "/hello"}`. Without the header the call is still `401`. In the console, reload the page (a key made elsewhere is not listed until you do), select **My API**, then **Hello**, open **Test**, choose **Choose a saved key** `My API key · primary · active`, and choose **Send request**; expect `200 OK` and your JSON.

To serve the API with no key, put `"subscription_required": false` in `my-api.json` and run `put-api` again.

## 6. Add a policy with a visible effect

Add a header to every response. In the console, open **My API**, **Hello**, then the **Design** tab. Under **Policy scope** choose `api / my-api` (the default scope is the operation; this one covers the whole API). Replace the **Policy XML** with the XML below and choose **Save policy**. On the command line, save the XML as `.run/policy.xml` and run `uv run apimsim set-policy api my-api --file .run/policy.xml`.

```xml
<policies>
  <inbound><base /></inbound>
  <backend><base /></backend>
  <outbound>
    <base />
    <set-header name="X-Served-By" exists-action="override"><value>my-gateway</value></set-header>
  </outbound>
  <on-error><base /></on-error>
</policies>
```

```bash
curl -si -H "Ocp-Apim-Subscription-Key: my-api-demo-key" http://localhost:8000/my-api/hello | grep -i '^x-served'
```

Expect `x-served-by: my-gateway`. In the console, **Test**, **Send request**, then open **Headers** under the response to see the same row.

For a limit instead, replace `<base />` in `<inbound>` with `<base /><rate-limit calls="3" renewal-period="60" />`. Calls 1 to 3 answer `200` and the fourth `429` with `retry-after: 60`.

## 7. Trace a call

The **Test** tab already traces: its response ends with a **Timeline** whose **BACKEND** step says `Backend answered 200 OK` and whose **OUTBOUND** step says `X-Served-By = my-gateway`. Choose **Open full trace** for the **Request traces** page. From the command line, ask for a debug token for this API and send it with the call:

```bash
DEBUG_TOKEN=$(curl -fsS -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"apiId":"my-api","purposes":["tracing"]}' \
  http://localhost:8000/apim/management/gateways/managed/listDebugCredentials |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')
curl -si -H "Ocp-Apim-Subscription-Key: my-api-demo-key" -H "Apim-Debug-Authorization: $DEBUG_TOKEN" \
  http://localhost:8000/my-api/hello | grep -i '^apim-trace-id'
```

Expect `apim-trace-id: trace-...`. Read it with `uv run apimsim trace <trace-id>`; it shows `"upstream_url": "http://host.docker.internal:9100/hello"`, `"status": 200` and `policy_steps` `forward-request` and `set-header`.

## 8. Save your work and start again from it

The configuration lives in the container's temporary filesystem and is lost when the container is replaced ([what survives](LOCAL-LIFECYCLE.md#what-survives)). Copy it out. `docker compose cp` cannot read that filesystem, so read the file from inside:

```bash
umask 077
docker compose -f compose.yml -f compose.public.yml exec -T apim-simulator \
  python -c 'import sys; sys.stdout.write(open("/tmp/apim-config.json").read())' > .run/saved-apim-config.json
```

The file holds your subscription key; `.run/` is gitignored. To see it work, stop everything and start again:

```bash
make down
make up
curl -s -o /dev/null -w "%{http_code}\n" -H "Ocp-Apim-Subscription-Key: my-api-demo-key" http://localhost:8000/my-api/hello
```

Expect `404`: the API is gone. Put the saved file back and ask the gateway to read it:

```bash
docker compose -f compose.yml -f compose.public.yml exec -T apim-simulator \
  python -c 'import sys; open("/tmp/apim-config.json", "w").write(sys.stdin.read())' < .run/saved-apim-config.json
TOKEN=$(curl -fsS -X POST http://localhost:8000/apim/oauth2/v2.0/token \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
curl -s -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/apim/reload
curl -si -H "Ocp-Apim-Subscription-Key: my-api-demo-key" http://localhost:8000/my-api/hello | grep -i '^HTTP\|^x-served'
```

Expect `"status":"reloaded"` with a count of routes, products and subscriptions, then `200 OK` and `x-served-by: my-gateway`. The saved file replaces everything the gateway holds, so edits made after you saved it are gone. When you are done, stop your service with Ctrl-C and remove the API with `uv run apimsim delete-api my-api --yes`.
