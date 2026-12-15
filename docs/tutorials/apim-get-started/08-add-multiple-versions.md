# 8 - Add multiple versions

Microsoft Learn equivalent tutorial: [Tutorial: Add multiple versions](https://learn.microsoft.com/en-us/azure/api-management/api-management-get-started-publish-versions)

## Create the example

Create an API with an Original version and a Path version, then call both through a published product.

```bash
./docs/tutorials/apim-get-started/tutorial08.sh --setup
./docs/tutorials/apim-get-started/tutorial08.sh --verify
```

Setup creates these local resources:

| Resource | Identifier or URL |
| --- | --- |
| Published product | `version-tutorial-product` |
| Source API, Original | `path-versioned-original`, `/path-versioned/echo` |
| Cloned version v2 | `path-versioned-v2`, `/path-versioned/v2/echo` |
| Version set | `tutorial-path-versions`, Segment scheme (the portal calls this Path) |
| Product subscription | `version-tutorial-sub`, local key `version-tutorial-key` |

The v2 API inherits the source's operations, schemas, policies, and product association. Setup then edits only the cloned echo operation to return `x-version: v2`. The Original API continues working at its previous URL without this header. The verification command checks both requests, product catalog visibility, and the existing Header version example.

Set `APIM_BASE`, `PATH_VERSIONED_PATH`, `PATH_VERSION_SET_ID`, `VERSION_PRODUCT_ID`, `VERSION_SUBSCRIPTION_ID`, or `VERSION_SUBSCRIPTION_KEY` to use different local inputs. Setup recreates its two Path API identifiers so it can be repeated; `--verify` performs read-only checks.

## Create a version in the browser

Start the stack with `make up`, then open the operator console at
[http://localhost:8000/apim/console/](http://localhost:8000/apim/console/). It connects by itself. Select **APIs** in the menu, then an existing API with operations and a product association.

1. Select **Versions**.
2. Enter a new **Version API ID** and **Version label**, such as `orders-v2` and `v2`.
3. Select an existing version set, or choose **Create a version set** and enter its ID.
4. For a new set, select **Path**, **Header**, or **Query**. For Header or Query, enter the selector name.
5. Select **Create version**. The console selects the new API.

The clone inherits the source API's product associations, operations, and
policies. If the source did not belong to a version set, it remains available
as **Original**. Open an operation in **Test** to call the new version. The
console adds the configured version selector to the request.

## Create a version through the management API

Start with an API containing operations. Publish a product explicitly, then associate it with the API:

```bash
export APIM_BASE=http://localhost:8000
TOKEN=$(curl -fsS -X POST "$APIM_BASE/apim/oauth2/v2.0/token" \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  "$APIM_BASE/apim/management/products/version-tutorial-product" \
  --data '{"name":"Version tutorial product","state":"published","require_subscription":true}'

curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  "$APIM_BASE/apim/management/apis/path-versioned-original" \
  --data '{"name":"Path versioned API","path":"path-versioned","upstream_base_url":"http://mock-backend:8080/api","products":["version-tutorial-product"]}'

curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  "$APIM_BASE/apim/management/apis/path-versioned-original/operations/echo" \
  --data '{"name":"Echo","method":"GET","url_template":"/echo"}'

curl -fsS -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  "$APIM_BASE/apim/management/apis/path-versioned-original/versions" \
  --data '{"version_id":"path-versioned-v2","api_version":"v2","version_set_id":"tutorial-path-versions","versioning_scheme":"Path"}'
```

The `TOKEN=` command signs in as the demo local client. The token lasts an hour. A `401` response means it has expired or the gateway restarted: run that command again to get a new one.

The version workflow creates or attaches the version set, snapshots revision 1, and retains the unversioned source as Original. New versions are independently editable. Existing API identifiers, duplicate version labels, and conflicting version-set settings return an error without changing the running configuration. To select different products for the clone, include `"products":["another-product"]`; omit `products` to inherit the source's links.

Request both APIs using a subscription to the product. The shortcut creates the following local subscription key:

```bash
curl -i -H 'Ocp-Apim-Subscription-Key: version-tutorial-key' \
  "$APIM_BASE/path-versioned/echo"
curl -i -H 'Ocp-Apim-Subscription-Key: version-tutorial-key' \
  "$APIM_BASE/path-versioned/v2/echo"
```

The portal catalog at `/apim/portal` lists Original and v2 under the published product. Its operation metadata includes the URL and selector headers required by each version. Exporting a version through `/apim/management/apis/<api-id>/export` produces OpenAPI with the matching public server URL or version selector.

## Use other versioning schemes

Use `"versioning_scheme":"Header","version_header_name":"x-api-version"` to select a version through a request header, or `"versioning_scheme":"Query","version_query_name":"api-version"` to select it through a query parameter. After a version set exists, omit `versioning_scheme` to reuse its settings. An unversioned Original is reached without a selector.

The shortcut also keeps the Header example, which you call with the all-APIs key it creates:

```bash
curl -i -H 'Ocp-Apim-Subscription-Key: tutorial-all-apis-key' -H 'x-api-version: v1' "$APIM_BASE/versioned/echo"
curl -i -H 'Ocp-Apim-Subscription-Key: tutorial-all-apis-key' -H 'x-api-version: v2' "$APIM_BASE/versioned/echo"
```

Expected verification includes `"version_description": "Original"`, both API identifiers in the product catalog, HTTP 200 for Original and v2, and `"x_version": "v2"` only for the modified version.
