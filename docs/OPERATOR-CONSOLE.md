# Operator Console

For scripted operation, the [agent operating model](AGENT-SYSTEM.md) documents CLI discovery, offline request previews, and effective-policy inspection over the same management API.

The menu on the left groups pages as the Azure portal does. The **APIs** page has separate API and operation navigation and **Design**, **Settings**, **Test**, **Versions**, **Revisions**, and **Changelog** tabs. It provides a focused workflow for managing APIs in the local APIM simulator. It is intended for simulator operations and authoring; it does not reproduce the full Azure portal.

## Connect

Start the simulator with `make up`, then open <http://localhost:8000/apim/console/>. The gateway serves the console, so the two always match: a gateway on port 8100 has its console at `http://localhost:8100/apim/console/`. On `localhost` it signs in by itself with the local demo client, and the top bar says **Connected**.

To use another client, choose **Sign out** and enter a Client ID and Client secret from `control_plane.local_clients`. The console exchanges them for a token at `/apim/oauth2/v2.0/token` and sends it as `Authorization: Bearer ...`; the gateway checks the signature, expiry and permissions.

The secret and the token are kept in memory only and nothing is saved in the browser, so a reload starts again with the local demo client, or asks you to sign in. If the gateway refuses the client, the console asks you to sign in.

If you already have a signed operator token, choose **Sign out** and paste it under **Signed token**, with or without `Bearer`. The console cannot renew a pasted token, so it asks you to sign in again when the token expires.

The console shows what the client or token allows:

| Sign-in | What you see |
| --- | --- |
| `contributor` | Everything |
| `reader` or `operator` | Everything except subscriptions and their keys. A `reader` also cannot send test calls or read traces. |
| Limited to some APIs | Only those APIs, with their settings, policies and revisions. Changes need the `contributor` role on the API. New versions, test calls, traces and the other pages are refused. |

You do not need to name the APIs: the gateway lists the ones the sign-in covers. When it refuses something else, the page says so.

### Start with sample data

The default stack has two small APIs, so many pages start empty. To fill them, start it with sample data:

```bash
APIM_SAMPLE_DATA=true make up
```

Everything in the default stack is still there, plus:

| Page | What you get |
| --- | --- |
| **APIs**, **Workspaces** | Pets and Orders, and a Returns API in its own workspace |
| **Products**, **Subscriptions** | Products with a call limit, an approval step and an unpublished state; subscriptions that are active, waiting for approval and suspended |
| **Named values**, **Backends**, **Policy fragments**, **Schemas** | A set that the sample APIs' policies use |
| **API tags**, **Users**, **Groups** | Tags on the APIs, and developers in two groups |
| **Analytics**, **Metrics**, **Logs**, **Request traces** | Calls that succeed and fail: 48 in the first few seconds, then one every ten seconds |

The sample calls have the user agent `apim-sample-data`. The setting applies to stacks that use the default configuration, `examples/basic.json`; a stack with its own configuration ignores it.

To return to the plain stack, run `make up` without the setting. Switching either way restarts the gateway, which loses changes you made in the console. To always start with sample data, put `APIM_SAMPLE_DATA=true` in a `.env` file at the root of the repository.

## Find your way around

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/console-overview-dark.png">
  <img src="images/console-overview-light.png" alt="The console's Overview page with sample data: the menu on the left and counts of each kind of resource.">
</picture>

The console opens on **Overview**, which lists what to try first and counts what is on the gateway. Choose a count to open its page. **Menu** hides the list of pages on the left. On **APIs** and **Request traces**, **Stack panels** puts the panels under one another at full width; they also stack by themselves where there is no room for columns. Both choices last until you reload.

| Group | Pages |
| --- | --- |
| | **Overview** |
| **APIs** | **Workspaces**, **APIs**, **Products**, **Subscriptions**, **Named values**, **Backends**, **Policy fragments**, **API tags**, **Schemas** |
| **Developer portal** | **Users**, **Groups** |
| **Monitoring** | **Analytics**, **Metrics**, **Logs**, **Request traces** |

The address names the page, so a reload or a bookmark returns to it.

Workspaces, named values, backends, policy fragments, tags, schemas, users and groups each have a list. Choose **Add** to create one, or choose its ID to edit or delete it. After a save, the page says how to use what you saved, such as `{{name}}` for a named value. If the gateway refuses, the page shows its reason. Settings the form does not show, such as a backend's circuit breaker, are kept. **Workspaces** also explains what a workspace is and how Azure differs. Use the management API to add resources to a workspace, assign tags, change group membership, or edit those settings.

The API Explorer searches API IDs, names, paths, and operation IDs, display names, methods, and templates. Selecting an API or operation opens its workflow and loads that resource’s policy scope. If an edit is dirty, changing the selected resource prompts before discarding it. Leaving the page also triggers the browser's unsaved-changes warning.

## API and operation authoring

Choose **Add API**, then **HTTP** or **OpenAPI**. HTTP opens the API settings form; OpenAPI creates and imports in one flow from a local JSON/YAML file or a supported document URL. An import failure leaves the created API available for correction and retry.

In **Settings**, create an API or edit its display name, path, upstream URL and prefix, and required-query translation behaviour. Save API applies only these edits while preserving the API's other configured fields and policy. Existing API settings can be edited without replacing its product links, protocols, version settings, tags, or policies.

Select an operation to edit its display name, HTTP method, URL template, and description. Creating or saving an operation preserves its imported request/response metadata and operation policy. Deleting APIs or operations requires an explicit browser confirmation.

OpenAPI import is available for a saved API. It keeps the API's web service URL; clear **Web service URL after the import** to use the `https` server in the document instead. Paste a document or provide a URL using a supported link format. Supported document scope is Swagger 2 JSON and OpenAPI 3.0.x and 3.1. The importer reports unsupported constructs instead of claiming support for the complete Azure APIM import surface. **Required query parameters** controls whether required query parameters are represented in operation templates or retained as query parameters.

## Analytics, metrics and logs

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/console-analytics-dark.png">
  <img src="images/console-analytics-light.png" alt="The Analytics page with the sample data's calls, errors and response times.">
</picture>

These pages update every five seconds while open. Choose a time range from 30 minutes to 24 hours.

| Page | What you can do |
| --- | --- |
| **Analytics** | See how many calls succeeded, were blocked or failed, and how long they took. Switch from **Timeline** to a table by API, operation, product, subscription or user. Calls are counted as Azure's reports count them: 401, 403 and 429 are blocked; 400 and 5xx are failed; 404 is other. |
| **Metrics** | Chart **Requests**, **Overall Duration of Gateway Requests** or **Duration of Backend Requests**, and split by a dimension such as `ApiId` or `GatewayResponseCode`. The metrics, aggregations and dimensions are Azure's. A split shows the five busiest values, then **Other**. |
| **Logs** | Search calls by the columns of Azure's `ApiManagementGatewayLogs` table, such as `ApiId:shop ResponseCode:4xx`. A word without a column searches them all. Choose a time to see every column. |

Move the pointer along a chart, or focus it and use the arrow keys, to read its values. **Show as a table** lists them all.

In Azure these pages need a diagnostic setting. Here they always work. The gateway keeps its latest 5,000 calls, and a restart or reset clears them. The page says when a time range has lost calls. **Logs** does not run KQL, and leaves out query strings because they can hold keys. Times are in milliseconds with decimals, because local calls are often faster than one.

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

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/console-policy-dark.png">
  <img src="images/console-policy-light.png" alt="The Design tab of a sample Pets operation, with its policy XML.">
</picture>

The **Design** workflow edits global, product, API, operation, and legacy route policy XML. Choose the scope, edit the document, and save. **Show effective policy** loads the composed policy as read-only XML. Product context is optional and can be changed to inspect product-specific inheritance. Switch back to **Edit scope policy** to author the selected resource's policy. Fragment includes are expanded in the effective view; other named-value placeholders remain authored.

The editor colours the XML, numbers its lines and names the first tag that does not match, with its line. The check is a hint: the gateway decides what is valid when you save. **Revert** reloads the saved policy.

After you have sent a request, **Save and resend** saves the policy and sends that request again. The response appears under the editor with what changed since the last send, such as a new header or a different status, followed by the timeline. Headers that differ on every call, such as `date`, are left out of the comparison.

## Test requests and traces

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/console-test-dark.png">
  <img src="images/console-test-light.png" alt="The Test tab: a call answered 200, with its timeline.">
</picture>

The **Test** workflow builds a request from the selected operation's imported metadata. Path, query, and header controls use available defaults, examples, and enumerated values. The request body starts with an imported example or a sample generated from its schema. The console adds configured API version and subscription key values to the appropriate header, query parameter, or path segment. Choose a saved subscription or paste a key. **Send request** calls the simulator's management replay endpoint. If the gateway refuses the subscription key, the console says what to do about it. The response shows its status, time, size and content type, then the body, headers and timeline. JSON is indented; **Raw** shows it as it came. **Copy as curl** copies the same request for a terminal, including any subscription key you chose. What you typed stays in the form when you save a policy or refresh.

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
| `1` to `9` | Open that page in the menu, counting from **Overview** |
| `?` | Show or hide the shortcuts. Click **✕**, outside the list, or **Shortcuts** again to close it |

The console is a simulator operator surface: it does not claim complete Azure portal parity, full OpenAPI import parity, or support for every APIM resource type.

## Revisions and change log

**Revisions** creates independent copies of the current API definition. A revision has its own settings, operations and policy snapshot. Revision URLs use `;rev=N` after the API suffix. Offline revisions reject gateway requests. **Make current** selects the default definition for requests without a revision selector. **Changelog** records release notes and promotes the selected revision; notes are also available in the consumer portal. Every API starts with revision 1, so you can publish a release straight away.
