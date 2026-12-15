# Plan: port the operator console to static files

Status: proposal, 2026-12-14. A prototype of Phase 2 and all ten steps of Phase 3 is on
the `prototype/static-console` branch: `app/console/`, served at `/apim/console/`, with
sign-in, the overview, the eight table-and-form areas, products, subscriptions,
request traces, analytics, metrics, logs, the API explorer, and and all six tabs of an
API: Design, Settings, Test, Versions, Revisions and Changelog. The React console is untouched.

## Why

apim-simulator and aifoundry-simulator are introduced together and should be built
the same way. Today they differ in one place: the operator console.

| | apim-simulator today | aifoundry-simulator | apim-simulator after the port |
| --- | --- | --- | --- |
| Console source | React 19 + TypeScript in `ui/` | plain HTML, JS and CSS in `app/console/` | plain HTML, JS and CSS in `app/console/` |
| Build step | `tsc -b && vite build` | none | none |
| Locked npm packages | 129 | 0 | 0 |
| Served by | its own nginx container, port 3007 | the Python app, `/foundry/console/` | the Python app, `/apim/console/` |
| Images to pin | Node build image, nginx runtime image | none extra | none extra |

Constraints, as stated by the maintainer:

- Fewer third-party packages, for supply-chain reasons.
- No chained dependencies: nothing that brings its own dependency tree.
- No shared third project as a library between the two simulators.

## What the console does today

The feature list the port has to cover, from `ui/src/areas.ts` and the seam analysis
of `ui/src/App.tsx`:

- **Shell**: header shared with the developer portal, side menu, hash navigation,
  light/dark appearance, keyboard shortcuts, status bar, unsaved-work guard.
- **Connection**: gateway address and management credentials, a local-demo shortcut,
  retry when the gateway is unreachable.
- **Overview**: what the gateway holds and what to try next.
- **Table-and-form areas**, all driven by one description table in `areas.ts`:
  workspaces, named values, backends, policy fragments, API tags, schemas, users, groups.
- **Products** and **subscriptions**.
- **APIs**: explorer and operation browser, API and operation authoring, policy editor
  with effective-policy view, mock response editor, operation test form, manual replay,
  API versions, revisions and releases with changelog.
- **Monitoring**: analytics, metrics charts, request traces with live polling and
  trace detail.

Size: about 10,500 lines of TypeScript, TSX and CSS, of which 1,246 lines are pure
view-model modules already covered by 43 `node --test` tests.

## Target shape

Follow the Foundry console, with one deliberate difference.

- `app/console/index.html`, `console.css` and JavaScript served by the Python app
  through a `StaticFiles` mount that sends `Cache-Control: no-cache`.
- Every API value reaches the page through `textContent`. No `innerHTML`, no `eval`,
  nothing loaded from another origin, no inline script or style.
- Python tests copied from Foundry's `tests/test_console.py` assert those rules.
- The DOM helpers (`h`, `table`, `field`, `confirmButton`, `toast`, `request`,
  `tabBar`; about 200 lines) are copied from Foundry's `console.js`, not packaged.

The difference: **native ES modules instead of one file.** Foundry's console is 1,473
lines for eight pages. This console has about twice the pages and far heavier ones
(policy editor, revisions, authoring); one file would be 5,000 to 6,000 lines, which
recreates the problem `App.tsx` has now. Browsers load `<script type="module">`
directly, so this needs no bundler: one entry module, one module per area, and the
pure view modules alongside. Foundry can adopt the same layout when it grows.

## Decisions needed before starting

1. **Same origin only, or keep "connect to any gateway"?** Today the console lives on
   port 3007 and is pointed at a gateway address kept in `localStorage`. Served by the
   gateway itself it can simply talk to its own origin, as Foundry's does. That removes
   the most tangled part of `App.tsx` (connection and sign-in: 38 cross-references) and
   the reliance on CORS, but you could no longer open one console and point it at a
   second simulator. Recommended: same origin only.
2. **Where credentials live.** The React console keeps the client secret and token in
   memory only, and stores just the gateway address in `localStorage`. Foundry keeps its
   admin key in `sessionStorage`, for the tab. Recommended: keep memory only; with same
   origin there is no address to store, so the console needs no browser storage at all.
3. **ES modules, as above, or strictly one file like Foundry.** Recommended: modules.
4. **Tests for the pure modules.** The 43 existing tests run under `node --test`, which
   needs Node installed but no packages. Recommended: keep them, so Node stays a tool
   on the developer's machine and stops being a build dependency of the product.

## What is lost

- **Type checking.** No `tsc`. JSDoc comments can document shapes but nothing enforces
  them. Foundry already works this way.
- **Biome linting of the console**, unless Biome is kept as a standalone binary.
- **Proof of equivalence.** This is a rewrite. It cannot be proven unchanged the way a
  refactor can; it can only be checked view by view in a browser.

## Order of work

Each phase leaves the repository working. The React console keeps running on port 3007
until the last phase, so the two can be compared side by side.

### Phase 0: write the checks first

There are no component tests, and `make smoke-authoring` covers authoring only. Before
porting anything, extend the existing Playwright smoke (`examples/portal`, three locked
packages, test-only) to walk every area of the **current** console: open it, read the
table, create, edit and delete one item, and for APIs save a policy, send a test call,
open a trace, and create a revision. Selectors go by role and label so the same script
runs against the new console.

Done when: the script passes against the React console.

### Phase 1: pure modules to plain JavaScript

Convert the nine view-model modules (`areas`, `management`, `management-auth`,
`monitoring-view`, `operation-test`, `policy-xml`, `request-filter`, `response-view`,
`trace-view`) from `.ts` to `.js` with JSDoc. Move the pure logic still inside `App.tsx`
out with them and give it tests: policy stage names, the operation test request builder,
revision and release ID helpers, the two search predicates, error-text parsing.

Done when: the 43 tests pass unchanged against the `.js` files, plus the new ones. This
phase is provable and is useful even if the port stops here.

### Phase 2: the shell

`app/console/` with the page frame, hash router, copied DOM helpers, sign-in, header
links matching `app/site_chrome.py`, appearance switch and status bar. Mount it at
`/apim/console/`. Add the Python tests.

Done when: the empty console loads, signs in and shows the overview.

### Phase 3: areas, simplest first

Ordered by how many cross-references each has in the current code.

1. The eight table-and-form areas. One table and one form builder driven by `areas.js`
   covers all of them.
2. Subscriptions, products, workspaces intro. In the prototype. Products use the same
   table and form as step 1, with a list of APIs to add or remove. Unlike the React
   console, a product or a subscription can be deleted, and rotating a key takes two
   clicks.
3. Traces, live request polling, trace detail. In the prototype. `trace-view` and
   `request-filter` are ported with their tests.
4. Analytics, metrics and logs. In the prototype. `monitoring-view` is ported with its
   tests, and the chart is inline SVG drawn by `line-chart.js`.
5. API explorer and operation browser. In the prototype.
6. Operation test form and manual replay. In the prototype, with the response panel.
   What the form sends is built by `operation-test.js`, which now has tests.
7. API and operation authoring, mock response editor, API versions. In the prototype.
   The ID of a saved API or operation cannot be changed, where the React console saved
   a copy under the new ID; deleting asks first, in a dialog that names what will go.
8. Policy editor and effective policy. In the prototype.
9. Revisions, releases and changelog. In the prototype.
10. Keyboard shortcuts and the unsaved-work guard, which touch every area. In the prototype.

Done when: the Phase 0 script passes against `/apim/console/` for each area as it lands.

### Phase 4: switch over and remove `ui/`

- Default `OPERATOR_CONSOLE_URL` to `/apim/console/`.
- Remove `ui/`, `compose.ui.yml`, the Node and nginx image pins, and the `ui` lines in
  `make frontend-check`, `scripts/check-version.sh` and `scripts/release.sh`.
- Update `tests/test_container_hardening.py`, `tests/test_site_chrome.py`,
  `tests/test_release_artifacts.py`, the diagrams, and the 28 documentation pages that
  mention the console, `ui/` or port 3007.

Deleting `ui/` needs explicit sign-off at that point.

## Behaviours to settle on the way

The seam analysis found four behaviours in the current console that may be bugs. A port
has to choose, and the choice should be written down next to the code:

- Choosing "All operations" on the Revisions tab empties the list without reloading it.
- The revision test shares its headers and body with the manual replay form.
- A dashboard refresh uses the trace that was selected when the refresh started.
- Loading the effective policy compares against the scope selected at render time.

## What this does not fix

- `app/static/scalar` holds a 1.25 MB vendored build of `@scalar/api-reference` for the
  developer portal. It is a copied file, not an installed package, but it is third-party
  code served by the product.
- `examples/todo-app/frontend-astro` locks 376 npm packages. It is an example, not the
  product.
- Playwright stays as a test-only tool in `examples/portal`.

## No shared library

The helpers the two consoles have in common are about 200 lines. Copying them costs
less than versioning, releasing and pinning a third project, and a third project would
itself be a dependency. Revisit if a third simulator appears, or if the same fix has to
be made by hand in both copies more than two or three times.

## The `App.tsx` split

Dropped. Restructuring a component that is about to be replaced is wasted work. The seam
analysis is kept as the feature inventory for Phase 3, and its list of pure logic is
Phase 1.
