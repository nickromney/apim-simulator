# Portal comparison fixture

## Run both browser smokes

Start Docker and install Node.js, npm, and Google Chrome. Make sure local ports
8700 and 3707 are free. From the repository root, run:

```sh
make smoke-browser
```

The target builds a slot-7 stack, runs the operator console authoring smoke,
then loads the Scalar fixture and runs the developer portal smoke. It prints a
new `.run/verify/browser-s7.*` directory with the smoke output, Compose logs,
and cleanup output. The target removes its stack even when a smoke fails and
returns a nonzero status if either smoke fails.

## Scalar browser lab

Run the versioned JSON echo fixture with:

```sh
make -C examples/portal up
make -C examples/portal smoke
make -C examples/portal down
```

Open <http://localhost:8000/apim/portal>. The smoke uses installed Google Chrome
and development-only Playwright tooling. To use a downloaded Chromium instead,
run `npm --prefix examples/portal exec -- playwright install chromium` and set
`PLAYWRIGHT_CHANNEL=chromium` when running smoke. `STACK_SLOT=1` shifts the
published port to 8100; `APIM_BASE_URL` can target another instance of this fixture.

The browser blocks every external request, renders the OpenAPI contract, selects
v2 and the custom subscription header, sends the example JSON, edits the body,
checks the actual response, verifies that the key is not persisted, then changes
identity and confirms that the previous key disappears. The fixture uses local
`return-response` policies and intentionally synthetic demo credentials.

## Creation and revision comparison

The OpenAPI document describes a small contract adapted from the platform subnet
calculator: Health and IPv4 subnet information. Its backend URL intentionally
uses `example.invalid`; importing it does not deploy or call a real backend.

The runtime fixture preserves the browser-verified HTTP creation/revision journey:
`subnetcalc-simulator-comparison`, Health operation, independent revisions 1 and
2, and a revision-2 release note. Local `return-response` policies identify the
revision without contacting a backend. Revision 2 is current; revision 1 remains
available through `;rev=1`.

Start it with:

```sh
docker compose -f compose.yml -f compose.public.yml -f compose.portal-journey.yml up --build -d
```

Open <http://localhost:8000/apim/console/>, which signs in by itself. These are local
development fixtures and use the repository's intentional demo credentials.
The normal stack's temporary runtime config resets when the container restarts;
this overlay reloads the recorded comparison fixture at startup.

The fixture also includes `subnetcalc-openapi`, imported from the same
`subnetcalc.openapi.json` file into the local simulator and the existing Azure
APIM service. It has `GET /health` and `POST /ipv4/subnet-info`, a JSON request
example, a referenced request schema, and 200 response descriptions. Both use
the placeholder backend; this proves management/import comparison, not real
backend connectivity. The original revision demo remains a separate API.

## Author APIs in the console

With the gateway running, run the browser check:

```sh
make smoke-authoring
```

From the repository root, use `make smoke-authoring STACK_SLOT=7` for an
existing slot-7 stack. The check creates an API with a response example, enables
mocking, publishes a product, approves a subscription, and creates a Path
version. It cleans up its own resources on completion. Set `APIM_BASE_URL`,
`APIM_CLIENT_ID`, and `APIM_CLIENT_SECRET` to target another local stack. Without
them the check signs in as the published demo client, `local-dev-client`.

## Refresh the screenshots

The pictures in `docs/images` (a light and a dark one of each) come from the sample data. Start a
stack with it, then retake them:

```sh
APIM_SAMPLE_DATA=true make up
make -C examples/portal screenshots
```

With a stack slot, for example next to another stack on port 8000, use
`STACK_SLOT=2 APIM_SAMPLE_DATA=true make up` and `make -C examples/portal screenshots STACK_SLOT=2`. The
script waits for the sample data's 48 calls, then opens each page in a test browser that answers every
`http://localhost:8000` request from your stack and refuses any other address. The pages therefore read
`http://localhost:8000` whichever port the stack uses. Set `ONLY=console-trace,portal` to retake some of them.
Look at each new image before you commit it: it should show the right page and theme, with data and no error
banner.
