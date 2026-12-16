# UX ideas

Ideas for making the simulator more pleasant to use, gathered on 6 December 2026 by two
research passes: one read the console, portal, CLI and gateway code; the other compared
the simulator with other local developer tools. Sizes are rough: S is under a day, M a few
days, L more. None of these changes what an API caller receives.

## Built

[UX pass, December 2026](UX-PASS-2026-12.md) describes each of these and the Laravel
Rust prototype that started the work.

| Idea | Where |
| --- | --- |
| `make up` waits until the gateway is healthy and prints its addresses | `Makefile` |
| A failed `make up` runs the doctor checks | `Makefile` |
| A config file that cannot be used stops with one message naming the file | `app/config.py`, `app/run_server.py` |
| The console connects to the local demo by itself and reconnects on reload | `app/console/console.js` |
| The trace list refreshes itself and its empty state explains how to record one | `app/console/traces-page.js` |
| A live list of every request, traced or not, with the reason for its answer (prototype) | `app/local_monitoring.py`, `app/console/traces-page.js` |
| A trace timeline grouped by Inbound, Backend, Outbound and On error (prototype) | `app/console/traces-page.js`, `app/console/trace-view.js` |
| Response strip, indented JSON, Copy as curl, and the timeline under the response | `app/console/response-panel.js`, `app/console/response-view.js` |
| **Save and resend** under the policy editor, with what changed since the last send | `app/console/policy-tab.js`, `app/console/response-view.js` |
| Coloured policy editor with line numbers, a mismatched-tag hint and Revert | `app/console/policy-editor.js`, `app/console/policy-xml.js` |
| Request filter (`status:4xx slow:>200`), **Errors only**, **Edit and resend** | `app/console/traces-page.js`, `app/console/request-filter.js` |
| Status readable without colour: a symbol and hover text | `app/console/dom.js` |
| Keyboard shortcuts and a progress bar | `app/console/shortcuts.js` |
| Text contrast of at least 4.5:1 in both themes; no sideways scroll at 375 and 768 px | `app/console/console.css` |
| A page for browsers at `GET /` | `app/landing_page.py` |
| One readable log line for each request on a terminal | `app/telemetry.py` |

## Ranked next

1. **Policy snippet menu** (M). Insert a correct skeleton for a policy element, listing
   only elements valid for the selected scope, generated from `app/policy_catalogue.py`.
2. **Say why a policy was refused** (S to M). A save that is not well-formed answers only
   "Invalid policies XML". Return the parser's line and reason; the editor can mark it.
3. **Failure explainer** (M). Extend the request list's plain-words reason to rate limits
   ("5 calls per 60s, resets in 23s") and failed policies, with a link to the cause.
4. **Portal "Quick operation check"** (S to M). Give it the same response strip, Copy as
   curl and a pre-filled key (`app/portal.py`).
5. **Links to a trace** (S). A URL that opens the console at one trace.

## Other ideas

- **Header rows in the Test tab** (S). An always-visible "Add header" row.
- **Saved notices** (S). A short "Saved" notice instead of the single status line.
- **Policy diff before Save** (M). Compare the edit with the saved XML.
- **Trace diff after a policy edit** (M). The response is compared today; the trace is not.
- **Command palette** (M). Cmd/Ctrl+K to find APIs, operations, policies and actions.
- **CLI summaries** (S). On a terminal, print a one-line outcome before the JSON
  (`app/cli.py`); keep pure JSON when piped.
- **Offline `validate` command and a JSON Schema for the config** (S and M).
- **First-run tour in the console** (M).
- **Save requests as a replayable collection** (L). Export for Bruno.

## Not UX, but found on the way

- Forwarded calls are 16 to 41% faster with `uvloop` and `sniffio`, now dependencies. See
  [UX pass, December 2026](UX-PASS-2026-12.md#speed).
- `httptools` is left out. It is faster on calls the gateway refuses itself, but it accepts
  a request with no `Host` header, or two, and answers 400 to an unknown method.
- No container image is published, so there is no one-line `docker run`. The release
  workflow would push `ghcr.io/<owner>/apim-simulator`, but its one run, for v0.4.0,
  failed.
