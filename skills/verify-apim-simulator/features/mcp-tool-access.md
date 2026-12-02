# MCP tool access

One MCP server sits behind two products. A key for the `mcp` product lists and calls every tool. A key for `mcp-math` lists only `add_numbers`, and the gateway refuses a call to any other tool without contacting the MCP server.

## Sub-features

- `mcp-list-all` returns `add_numbers` and `uppercase` for `mcp-demo-key`.
- `mcp-list-filtered` returns only `add_numbers` for `mcp-math-demo-key`.
- `mcp-call-refused` returns JSON-RPC error `-32601` for a hidden tool.
- `mcp-call-allowed` returns the tool result for an allowed tool.

## How to get to it (user POV)

- POST JSON-RPC messages to `http://127.0.0.1:8700/mcp` with a subscription key, or point an MCP client at that URL.

## Driving it with control.sh

Preconditions:

- `control.sh --execute launch mcp` printed `ready` and `doctor` prints `OK`.
- Every request below also carries `Content-Type: application/json` and `Accept: application/json, text/event-stream`.

- **No key.** `control.sh --execute request POST /mcp '--data={"jsonrpc":"2.0","id":1,"method":"tools/list"}'` gives `status=401`.
- **Unrestricted list.** The same request with `Ocp-Apim-Subscription-Key: mcp-demo-key` gives `status=200` and both tool names.
- **Filtered list.** The same request with `Ocp-Apim-Subscription-Key: mcp-math-demo-key` gives `status=200` and a `tools` array that holds only `add_numbers`.
- **Refused call.** With the `mcp-math-demo-key` header, `--data={"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"uppercase","arguments":{"text":"hi"}}}` gives `status=200` and `"code": -32601` with `Tool disabled by API Management policy: uppercase`.
- **Allowed call.** With the same header, a `tools/call` for `add_numbers` with `{"a":2,"b":3}` gives `status=200` and `"sum":5`.
- **Both keys with a real MCP client.** `control.sh --execute smoke` prints `restricted tools: add_numbers` and `restricted uppercase: -32601 …`, with `exit=0`.

## Gotchas

- A refused call is a 200 with a JSON-RPC `error`, not an HTTP error status. Check the body.
- The filtered list is the gateway's JSON; the unfiltered list is the server's own bytes, so spacing differs between the two.
