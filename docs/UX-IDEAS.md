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
| The console connects to the local demo in one click and reconnects on reload | `ui/src/App.tsx` |
| The trace list refreshes itself and its empty state explains the trace header | `ui/src/App.tsx` |
| A live list of every request, traced or not, with the reason for its answer (prototype) | `app/local_monitoring.py`, `ui/src/TracePanels.tsx` |
| A trace timeline grouped by Inbound, Backend, Outbound and On error (prototype) | `ui/src/TracePanels.tsx`, `ui/src/trace-view.ts` |

## Ranked next

1. **Response viewer for the Test tab** (S to M). Show `200 OK · 42 ms · 1.3 KB ·
   application/json` above the response, format JSON, add Raw/Pretty and Copy as curl.
   Today `ReplayOutput` in `ui/src/App.tsx` shows a bare status and two `<pre>` blocks.
2. **A page at `GET /`** (S). When a browser asks for `/`, answer with a small page: links
   to the portal and console, the configured route prefixes, one curl that works. Keep
   the JSON for every other `Accept`. The JSON hint also tells the reader to run
   `make up-ui`, which is only an alias for `make up`.
3. **Replay, and edit and resend, from a request row** (M). Resend a listed request with
   the trace header on, or change its method, path, headers, body or subscription key
   first. ngrok's inspector does this.
4. **Send and see** (M). Show the trace timeline under the response in the Test tab, so
   editing a policy, sending and reading the trace happen on one screen. Add
   Cmd/Ctrl+Enter to send.
5. **Readable request lines in the terminal** (S). When output is a terminal, print one
   line per request (`12:01:04 GET /api/echo 200 14ms`). Keep JSON for machines. Today
   the boot log is JSON and nothing is printed per request.

## Other ideas from the code

- **XML-aware policy editor** (M). The policy editor is a plain `<textarea>`. Add
  colouring, line numbers, a well-formedness check as you type and Cmd/Ctrl+S.
- **Policy snippet menu** (M). Insert a correct skeleton for a policy element, listing
  only elements valid for the selected scope, generated from `app/policy_catalogue.py`.
- **Trace list filters** (S). Filter box, "errors only" and "follow latest" on the lists.
- **Header presets in the Test tab** (S). An always-visible "Add header" row, primary or
  secondary key choice, and Copy as curl.
- **Progress bar and toasts** (S). A thin bar while the console is busy and a short
  "Saved" notice, replacing the single status line.
- **Keyboard shortcuts** (S to M). Save, send, switch areas, focus search, and a `?`
  sheet. The console has no keyboard handlers today.
- **Policy diff before Save** (M). Compare the edit with the saved XML and offer Revert.
- **Narrow-screen and focus pass** (S). Check 375, 768 and 1280 px, focus rings and
  wrapping of long `<pre>` lines. Not yet looked at in a browser.
- **Portal "Quick operation check"** (S to M). Give it the same response strip, Copy as
  curl and a pre-filled key (`app/portal.py`).
- **CLI summaries** (S). On a terminal, print a one-line outcome before the JSON
  (`app/cli.py`); keep pure JSON when piped.

## Other ideas from comparable tools

- **Trace diff after a policy edit** (M). Replay the last request after saving a policy
  and show the old and new traces side by side.
- **Filter language for requests** (S). `status:4xx`, `api:petstore`, `slow:>200ms`, as
  mitmproxy and ngrok do.
- **Command palette** (M). Cmd/Ctrl+K to find APIs, operations, policies and actions.
- **Copy as curl and links to a trace** (S). A URL that opens the console at one trace.
- **Failure explainer** (M). Extend the request list's plain-words reason to rate limits
  ("5 calls per 60s, resets in 23s") and failed policies, with a link to the cause.
- **Offline `validate` command and a JSON Schema for the config** (S and M).
- **First-run tour in the console** (M).
- **Save requests as a replayable collection** (L). Export for Bruno.
- **Split the console file and add design tokens** (L). `ui/src/App.tsx` is about 3,300
  lines; this makes the other console ideas cheaper.

## Not UX, but found on the way

- Every forwarded request tries four times to import `sniffio`, which is not installed,
  at about 25 µs a try: roughly 10% of the request. Adding `sniffio` as a dependency
  should remove it. Not measured, because installing it was not approved.
- `uvicorn[standard]` (httptools and uvloop) would replace the pure-Python HTTP parser
  and event loop. Not measured, for the same reason.
- No container image is published, so there is no one-line `docker run`. The release
  workflow would push `ghcr.io/<owner>/apim-simulator`, but its one run, for v0.4.0,
  failed.
