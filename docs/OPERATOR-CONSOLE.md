# Operator Console

For scripted operation, the [agent operating model](AGENT-SYSTEM.md) documents CLI discovery, offline request previews, and effective-policy inspection over the same management API.

The browser UI uses a compact Azure APIM-inspired layout with separate API and operation navigation and **Design**, **Settings**, **Test**, **Versions**, **Revisions**, and **Changelog** tabs. It provides a focused workflow for managing APIs in the local APIM simulator. It is intended for simulator operations and authoring; it does not reproduce the full Azure portal.

## Connect

Start the simulator with its management plane enabled, then open the UI. Enter the gateway base URL, choose **Local client** and enter a Client ID and Client secret from `control_plane.local_clients`, or choose **Signed operator token** and paste a token you already hold, then choose **Connect**. A local client's credentials are exchanged for a token at `/apim/oauth2/v2.0/token`. The console sends `Authorization: Bearer ...`; the gateway verifies the signature, expiry and permissions. **Load Local Demo** connects to the default local stack in one click.

Credential fields are masked and kept in memory. Only the gateway URL is saved; saving settings also removes any previously saved credentials. Reloading requires entering credentials again, except for the local demo, which reconnects by itself. A 401 clears the active credential and opens the connection panel so you can sign in again (a token lasts an hour by default, and stops working if the gateway restarts without `APIM_CONTROL_PLANE_SIGNING_KEY`) and reconnect.

Reader and operator tokens can connect without access to subscription secrets:
when the full summary is forbidden, the console loads permitted API, service,
product and version metadata instead. Forbidden trace collections are left empty.
For an API-scoped token, enter its known **API ID for scoped access**; the console
loads that API directly without requesting global collections. Editing, policy
content, replay and trace actions still require their gateway permissions.

The API Explorer searches API IDs, names, paths, and operation IDs, display names, methods, and templates. Selecting an API or operation opens its workflow and loads that resource’s policy scope. If an edit is dirty, changing the selected resource prompts before discarding it. Leaving the page also triggers the browser's unsaved-changes warning.

## API and operation authoring

Choose **New API**, then **HTTP** or **OpenAPI**. HTTP opens the API settings form; OpenAPI creates and imports in one flow from a local JSON/YAML file or a supported document URL. An import failure leaves the created API available for correction and retry.

In **Settings**, create an API or edit its display name, path, upstream URL and prefix, and required-query translation behaviour. Save API applies only these edits while preserving the API's other configured fields and policy. Existing API settings can be edited without replacing its product links, protocols, version settings, tags, or policies.

Select an operation to edit its display name, HTTP method, URL template, and description. Creating or saving an operation preserves its imported request/response metadata and operation policy. Deleting APIs or operations requires an explicit browser confirmation.

OpenAPI import is available for a saved API. Paste a document or provide a URL using a supported link format. Supported document scope is Swagger 2 JSON and OpenAPI 3.0.x (through 3.0.4); OpenAPI 3.1 is rejected. Version 3.0.4 is a local extension beyond the 3.0.3 limit listed in Microsoft's import restrictions. The importer reports unsupported constructs instead of claiming support for the complete Azure APIM import surface. **Required query parameters** controls whether required query parameters are represented in operation templates or retained as query parameters.

## Products and mock responses

Open **Products** to create or edit a product, change its publication state,
and associate or remove APIs. Product settings include subscription requirements
and approval. Publication controls consumer portal discovery.

Select an operation in **Settings** to edit response representations and examples.
The mock response editor enables a `mock-response` policy for a selected status
and content type. Use **Test** to call the operation and inspect the result.
Existing response metadata and policies remain in place when editing supported
fields. The simulator supports a subset of Azure's mock behaviour.

## Versions

Select an API and open **Versions** to clone it into a new version. Choose a new
version set or reuse an existing one. A new set can use Path, Header, or Query;
Header and Query require a selector name. The clone inherits the source's product
associations, operations, and policies. When the source has no version set, it
remains available as Original. Versions can be edited independently.

## Policies

The **Design** workflow edits global, product, API, operation, and legacy route policy XML. Choose the scope, edit the document, and save. **Show effective policy** loads the composed policy as read-only XML. Product context is optional and can be changed to inspect product-specific inheritance. Switch back to **Edit scope policy** to author the selected resource's policy. Fragment includes are expanded in the effective view; other named-value placeholders remain authored.

The editor colours the XML, numbers its lines and names the first tag that does not match, with its line. The check is a hint: the gateway decides what is valid when you save. **Revert** reloads the saved policy.

After you have sent a request, **Save and resend** saves the policy and sends that request again. The response appears under the editor with what changed since the last send, such as a new header or a different status, followed by the timeline. Headers that differ on every call, such as `date`, are left out of the comparison.

## Test requests and traces

The **Test** workflow builds a request from the selected operation's imported metadata. Path, query, and header controls use available defaults, examples, and enumerated values. The request body starts with an imported example or a sample generated from its schema. The console adds configured API version and subscription key values to the appropriate header, query parameter, or path segment. Choose a saved subscription or paste a key. **Send request** calls the simulator's management replay endpoint. The response shows its status, time, size and content type, then the body, headers and timeline. JSON is indented; **Raw** shows it as it came. **Copy as curl** copies the same request for a terminal, including any subscription key you chose. What you typed stays in the form when you save a policy or refresh.

**Request traces** opens with **Requests**: every call the gateway answered, newest first, with its status, duration and, in plain words, why it was answered that way, such as a missing subscription key or a path that matches no API. A call needs no header to appear here. The list and the Trace Ledger update every few seconds while the tab is open. A traced request has an **Open trace** link: one sent from the **Test** tab, or one that carried a debug token in `Apim-Debug-Authorization`. Each status has a symbol (`✓` success, `→` redirect, `!` refused, `✕` failed) and says what it means when you point at it, so you do not need to tell the colours apart.

Type in the filter box to narrow the list. Words match the path, method, route or reason. `status:4xx`, `status:404`, `method:post`, `api:demo` and `slow:>200` (milliseconds) narrow it further, and every term must match. **Errors only** keeps 400 and above.

**Edit and resend** fills in **Manual replay** from a listed call. A traced call brings its query and headers; for any other call only the method and path are known. Add the body yourself.

**Manual replay** remains available for arbitrary method, path, headers, and body. The Trace Ledger shows route, status, duration, upstream and correlation details. Its **Timeline** groups the trace under Inbound, Backend, Outbound and On error, with each step's elapsed time; select a step to see what it recorded. Ordered policy steps and raw JSON remain available for inspection. Subscription cards retain approval/rejection and primary/secondary key rotation actions.

## Keyboard shortcuts

| Keys | Action |
| --- | --- |
| ⌘ or Ctrl + Enter | Send the request, or save the form you are in |
| ⌘ or Ctrl + S | Save the form you are in |
| `/` | Search APIs and operations |
| `1` to `4` | Open APIs, Products, Subscriptions or Request traces |
| `?` | List the shortcuts |

The console is a simulator operator surface: it does not claim complete Azure portal parity, full OpenAPI import parity, or support for every APIM resource type.

## Revisions and change log

**Revisions** creates independent copies of the current API definition. A revision has its own settings, operations and policy snapshot. Revision URLs use `;rev=N` after the API suffix. Offline revisions reject gateway requests. **Make current** selects the default definition for requests without a revision selector. **Changelog** records release notes and promotes the selected revision; notes are also available in the consumer portal.
