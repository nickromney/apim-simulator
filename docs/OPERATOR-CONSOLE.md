# Operator Console

For scripted operation, the [agent operating model](AGENT-SYSTEM.md) documents CLI discovery, offline request previews, and effective-policy inspection over the same management API.

The browser UI uses a compact Azure APIM-inspired layout with separate API and operation navigation and **Design**, **Settings**, **Test**, **Versions**, **Revisions**, and **Changelog** tabs. It provides a focused workflow for managing APIs in the local APIM simulator. It is intended for simulator operations and authoring; it does not reproduce the full Azure portal.

## Connect

Start the simulator with its management plane enabled, then open the UI. Enter the gateway base URL, choose **Signed operator token**, paste a JWT from the configured local operator issuer, and choose **Connect**. The console sends `Authorization: Bearer ...`; the gateway verifies the signature, expiry and permissions. Choose **Local tenant key** for stacks that explicitly permit that mode. **Load Local Demo** fills the demo URL and key for the current page session; choose **Connect** afterward.

Credential fields are masked and kept in memory. Only the gateway URL is saved; saving settings also removes old saved tenant credentials. Reloading requires entering credentials again. A 401 clears the active credential and opens the connection panel so you can enter a fresh token or key and reconnect.

Reader and operator tokens can connect without access to subscription secrets:
when the full summary is forbidden, the console loads permitted API, service,
product and version metadata instead. Forbidden trace collections are left empty.
For an API-scoped token, enter its known **API ID for scoped access**; the console
loads that API directly without requesting global collections. Editing, policy
content, replay and trace actions still require their gateway permissions.

The API Explorer searches API IDs, names, paths, and operation IDs, display names, methods, and templates. Selecting an API or operation opens its workflow and loads that resource’s policy scope. If an edit is dirty, changing the selected resource prompts before discarding it. Leaving the page also triggers the browser's unsaved-changes warning.

## API and operation authoring

Choose **New API**, then **HTTP** or **OpenAPI**. HTTP opens the API settings form; OpenAPI creates and imports in one flow from a local JSON/YAML file or a supported document URL. An import failure leaves the created API available for correction and retry.

In **Settings**, create an API or edit its display name, path, upstream URL and prefix, and required-query translation behavior. Save API applies only these edits while preserving the API's other configured fields and policy. Existing API settings can be edited without replacing its product links, protocols, version settings, tags, or policies.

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
fields. The simulator supports a subset of Azure's mock behavior.

## Versions

Select an API and open **Versions** to clone it into a new version. Choose a new
version set or reuse an existing one. A new set can use Path, Header, or Query;
Header and Query require a selector name. The clone inherits the source's product
associations, operations, and policies. When the source has no version set, it
remains available as Original. Versions can be edited independently.

## Policies

The **Design** workflow edits global, product, API, operation, and legacy route policy XML. Choose the scope, edit the document, and save. **Show effective policy** loads the composed policy as read-only XML. Product context is optional and can be changed to inspect product-specific inheritance. Switch back to **Edit scope policy** to author the selected resource's policy. Fragment includes are expanded in the effective view; other named-value placeholders remain authored.

## Test requests and traces

The **Test** workflow builds a request from the selected operation's imported metadata. Path, query, and header controls use available defaults, examples, and enumerated values. The request body starts with an imported example or a sample generated from its schema. The console adds configured API version and subscription key values to the appropriate header, query parameter, or path segment. Choose a saved subscription or paste a key. **Send request** calls the simulator's management replay endpoint and shows response status, body, headers, and its trace link.

**Request traces** opens with **Requests**: every call the gateway answered, newest first, with its status, duration and, in plain words, why it was answered that way, such as a missing subscription key or a path that matches no API. A call needs no header to appear here. The list and the Trace Ledger update every few seconds while the tab is open. A request sent with `x-apim-trace: true` has an **Open trace** link.

**Manual replay** remains available for arbitrary method, path, headers, and body. The Trace Ledger shows route, status, duration, upstream and correlation details. Its **Timeline** groups the trace under Inbound, Backend, Outbound and On error, with each step's elapsed time; select a step to see what it recorded. Ordered policy steps and raw JSON remain available for inspection. Subscription cards retain approval/rejection and primary/secondary key rotation actions.

The console is a simulator operator surface: it does not claim complete Azure portal parity, full OpenAPI import parity, or support for every APIM resource type.

## Revisions and change log

**Revisions** creates independent copies of the current API definition. A revision has its own settings, operations and policy snapshot. Revision URLs use `;rev=N` after the API suffix. Offline revisions reject gateway requests. **Make current** selects the default definition for requests without a revision selector. **Changelog** records release notes and promotes the selected revision; notes are also available in the consumer portal.
