# 7 - Add revisions

Microsoft Learn equivalent tutorial: [Tutorial: Use revisions](https://learn.microsoft.com/en-us/azure/api-management/api-management-get-started-revise-api)

Create a revision, test it without changing the current API, and publish it.

## Create and test revisions

The setup recreates the tutorial gateway. [Save any edits you want to keep](../../LOCAL-LIFECYCLE.md#save-edits-before-stopping) first.

From the repo root:

```bash
./docs/tutorials/apim-get-started/tutorial07.sh --setup
./docs/tutorials/apim-get-started/tutorial07.sh --verify

export APIM_BASE=http://localhost:8000
TOKEN=$(curl -fsS -X POST "$APIM_BASE/apim/oauth2/v2.0/token" \
  -d grant_type=client_credentials -d client_id=local-dev-client \
  -d client_secret=local-dev-client-secret |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
```

The `TOKEN=` command signs in as the demo local client. The token lasts an hour. A `401` response means it has expired or the gateway restarted: run that command again to get a new one.

Setup recreates the tutorial gateway and imports the local mock API. It then performs these steps:

1. Keep revision 1 current and online.
2. Copy its definition into revision 2 and add a `POST /test` operation that
   returns `{"sampleField":"revision-two"}`. Existing operations stay in both revisions.
3. Verify the default URL and revision 1 return `404` for the new operation,
   while `tutorial-api;rev=2/test` returns `200`. Revision 1's existing health
   operation still returns `200`.
4. Create the `public` release for revision 2. Verify the default URL now exposes
   the new operation.
5. Take revision 1 offline. Verify its existing health route returns `404`,
   and an unknown revision also returns `404`.

The revision management endpoint accepts a `definition` snapshot containing the
API configuration and its operations. The companion script copies revision 1's
snapshot before editing revision 2, which keeps changes isolated until release.

Create a release to make an existing revision current:

```bash
curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  "$APIM_BASE/apim/management/apis/tutorial-api/releases/public" \
  --data '{"notes":"Published revision","revision":"2"}'
```

Setup also creates the subscription key `tutorial-all-apis-key`, which works for every API.
After setup, inspect the current and explicit revision routes:

```bash
curl -i -X POST -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" \
  "$APIM_BASE/tutorial-api/test"
curl -i -X POST -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" \
  "$APIM_BASE/tutorial-api;rev=2/test"
curl -i -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" \
  "$APIM_BASE/tutorial-api;rev=1/health"
curl -i -X POST -H "Ocp-Apim-Subscription-Key: tutorial-all-apis-key" \
  "$APIM_BASE/tutorial-api;rev=999/test"
```

Expected statuses are `200`, `200`, `404`, and `404`, respectively. The two
successful responses contain `{"sampleField":"revision-two"}`. `--verify` checks
these routes and the current-revision and release metadata without changing state.

## View release notes in the portal

To see release notes in the developer portal catalog, associate the API with a
visible published product. This exercise does not create a product.
