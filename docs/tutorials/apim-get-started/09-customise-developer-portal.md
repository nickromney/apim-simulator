# 9 - Customize the developer portal

Microsoft Learn equivalent tutorial: [Tutorial: Access and customise the developer portal](https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-developer-portal-customize)

Customize your developer portal's branding, pages, and images, then preview and
publish your changes. Draft content and uploaded images remain private until
you publish them.

## Start the local tutorial

From the repository root:

```bash
export APIM_BASE=http://localhost:8000
TOKEN=$(curl -fsS -X POST "$APIM_BASE/apim/oauth2/v2.0/token" \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
./docs/tutorials/apim-get-started/tutorial09.sh --setup
./docs/tutorials/apim-get-started/tutorial09.sh --verify
```

The `TOKEN=` command signs in as the demo local client. The token lasts an hour. A `401` response means it has expired or the gateway restarted: run that command again to get a new one.

Setup starts the local stack, publishes an approval-gated product, and creates
its API. It then uploads a PNG, edits branding and pages, previews the draft,
checks that visitors cannot see the draft, and publishes it. Finally, it requests a
subscription, checks that its pending key receives HTTP 401, approves it, and
calls the API with the active key. `--verify` checks the published state and
approved subscription without restarting the stack.

The script publishes a baseline portal before editing. This lets you check that
new draft changes and uploaded images remain private until publication.

## Customize and publish in the browser

1. In [the operator console](http://localhost:3007), select **Edit developer
   portal** in the top **Applications** navigation, next to **Developer portal**.
   You can also open [the portal editor directly](http://localhost:8000/apim/portal/editor).
   Enter the Client ID `local-dev-client` and Client secret `local-dev-client-secret`, or paste a token, and select **Open saved draft**.
2. In **Media library**, upload a PNG, JPEG, or WebP image. Each image can be up
   to 2 MiB; the library holds ten images. Choose it under **Saved images** and
   select **Use as logo** or **Use as background**. You can also enter an
   HTTP(S) image URL in the corresponding field.
3. Change **Site title**, **Primary color**, **Background color**, and **Theme**.
   Choose system sans-serif, serif, or monospace for **Body font** and **Heading
   font**. Choose filled or outline for **Button style**, and square, rounded,
   or pill for **Button corners**. These styles apply to the simulator's portal
   pages and buttons. Branding and navigation apply to the home page and other
   pages.
4. Under **Pages and navigation**, edit a page's heading and text. Enter a new
   address such as `getting-started` and select **Add page**. Pages become links
   in the shared navigation. Page text is escaped as plain text.
5. Select **Save draft**, then **Preview saved draft**. Preview runs in the
   editor and includes privately uploaded images. Preview and publish use the
   saved draft; save any further form changes first.
6. Open [the visitor portal](http://localhost:8000/apim/portal) in a separate
   browser session. It still displays the preceding publication.
7. Select **Publish saved draft**, then refresh the visitor portal. Its title,
   colors, pages, and images now match the saved draft.

The default Docker stack clears portal changes when it stops. To keep your
changes, see [Save edits and reset a stack](../../LOCAL-LIFECYCLE.md).

## Discover, subscribe, and try an API

Open [the consumer portal](http://localhost:8000/apim/portal). Choose `demo-dev`
as the acting user.

Find **Portal Premium** in the catalog and request a subscription. Its approval
setting creates a `submitted` subscription. In [the operator
console](http://localhost:3007), approve the subscription; refresh the consumer
portal and use its key in **Try it** to call `GET /portal-hello/health`.

For versioned APIs, choose the logical **API**, then **Version** and
**Operation**. Original versions use the unversioned request. The console
places named versions in the path segment, version header, or query parameter
configured by their version set.

To create the product manually, explicitly publish it:

```bash
curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  "$APIM_BASE/apim/management/products/portal-premium" \
  --data '{"name":"Portal Premium","state":"published","require_subscription":true,"approval_required":true}'
```

New products begin unpublished. Open products and unpublished products are
visible only to the administrators group. Product terms must be accepted
before subscribing, and each developer can request additional subscriptions
up to the product's configured limit.

## Use the portal API

| Action | Local endpoint |
| --- | --- |
| Read or save the draft | `GET` / `PUT /apim/portal/editor/draft` |
| Upload an image | `POST /apim/portal/editor/media` with `name`, `content_type`, and `content_base64` |
| Preview a saved page | `GET /apim/portal/editor/preview?slug=home` |
| Publish the saved draft | `POST /apim/portal/editor/publish` |
| Read the published snapshot | `GET /apim/portal/content` |
| View a published page | `GET /apim/portal/pages/getting-started` |
| Fetch a published image | `GET /apim/portal/media/{id}` |

The first four actions require a bearer token. An uploaded image's public URL
returns HTTP 404 until a snapshot containing it is published.
