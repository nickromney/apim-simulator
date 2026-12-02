# MCP tool access by product

One MCP server sits behind the gateway at `/mcp`. Two products share it, and
the subscription key you call with decides which tools you can list and call.

| Key | Product | Tools |
| --- | --- | --- |
| `mcp-demo-key` | `mcp` | `add_numbers`, `uppercase` |
| `mcp-math-demo-key` | `mcp-math` | `add_numbers` |

## Try it

Start the stack and run the smoke test, which checks both keys:

```bash
make up-mcp
```

```bash
make smoke-mcp
```

List the tools with the restricted key. Only `add_numbers` comes back:

```bash
curl -s http://localhost:8000/mcp -H 'Ocp-Apim-Subscription-Key: mcp-math-demo-key' -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Call the hidden tool with the same key. The gateway answers without calling
the MCP server:

```bash
curl -s http://localhost:8000/mcp -H 'Ocp-Apim-Subscription-Key: mcp-math-demo-key' -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"uppercase","arguments":{"text":"hi"}}}'
```

```json
{"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "Tool disabled by API Management policy: uppercase"}}
```

## How it works

Azure API Management has no per-tool setting for an MCP server, so tool access
is written as policy. The `mcp-math` product policy in [http.json](http.json)
names its allowed tools and includes two fragments from [fragments](fragments):

```xml
<policies>
  <inbound>
    <base />
    <set-variable name="mcp-allowed-tools" value="add_numbers" />
    <include-fragment fragment-id="mcp-tool-access-inbound" />
  </inbound>
  <backend>
    <base />
  </backend>
  <outbound>
    <base />
    <include-fragment fragment-id="mcp-tool-access-outbound" />
  </outbound>
  <on-error>
    <base />
  </on-error>
</policies>
```

- `mcp-tool-access-inbound` refuses a `tools/call` for a tool that is not in
  the list.
- `mcp-tool-access-outbound` removes the same tools from the server's
  `tools/list` answer, keeping the server's own descriptions and schemas.

Use both. Hiding a tool without blocking the call only stops clients that do
not guess or cache its name.

To give another group of callers a different set, add a product with its own
`mcp-allowed-tools` value and add it to the route's `products`.

To decide by token instead of by product, validate the token and take the list
from a claim. A multi-valued claim reads as a comma-separated string:

```xml
<validate-jwt header-name="Authorization" require-scheme="Bearer" output-token-variable-name="jwt">
  <openid-config url="https://login.example.com/.well-known/openid-configuration" />
</validate-jwt>
<set-variable name="mcp-allowed-tools" value="@(((Jwt)context.Variables[&quot;jwt&quot;]).Claims.GetValueOrDefault(&quot;tools&quot;, &quot;&quot;))" />
<include-fragment fragment-id="mcp-tool-access-inbound" />
```

## Limits

- The outbound fragment reads the response body, so the gateway buffers
  responses for callers of that product. A `tools/list` answer sent as
  `text/event-stream` cannot be filtered and is replaced with JSON-RPC error
  `-32603`. The example server answers in plain JSON.
- A paged `tools/list` is filtered one page at a time, so a page can come back
  with fewer tools than the server sent.
