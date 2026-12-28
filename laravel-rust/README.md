# APIM gateway on Laravel Rust (prototype)

A prototype port of the gateway's request path to [Laravel for Rust](https://laravel.com/rust)
0.4.0 (beta), to see how much code it takes there and how fast it runs. It reads the same
JSON configuration file as the Python simulator.

It ports one slice:

| Step | Python | Here |
| --- | --- | --- |
| Find the API and operation | `app/proxy.py` | `gateway::Config::api_for`, `Api::operation_for` |
| Check the subscription key | `app/security.py` | `http::handlers::proxy::handle` |
| Run policies | `app/policy.py` | `gateway::Policies` (five elements, literal values) |
| Call the backend and answer | `app/request_pipeline.py` | `http::handlers::proxy::handle` |

Nothing else is ported. There are no policy expressions (`@(...)`), no policy scopes other
than the API, no API versions or revisions, no OIDC, no tracing, no response cache, no
backend pools, no management API, no developer portal and no operator console. A policy
that uses an expression or an unsupported element stops the application at start-up, so
it never runs half a policy.

The supported policy elements are `set-header`, `set-query-parameter`, `rewrite-uri`,
`rate-limit` and `return-response`.

## Running it

```shell
cp .env.example .env
cargo run --release -- serve --port 3122
cargo test
```

`APIM_CONFIG_PATH` in `.env` names the configuration file. `bench/config.json` has three
APIs: one open, one that needs a subscription key and runs policies, and one that answers
with `return-response`.

## Same answers as Python

`bench/parity.sh` sends eleven requests to both gateways and compares the status, the
policy-set headers and the body. All eleven match: forwarded calls, missing and wrong
keys, a key in the query string, mixed-case paths, an unknown API, an unknown operation
and a canned reply.

Known differences, outside those eleven:

- `rate-limit` uses Laravel's limiter, which is a token bucket. APIM and the Python
  simulator count calls in a fixed window.
- The Python gateway adds `x-apim-simulator` and correlation headers to responses. This
  port does not.
- `"allow_anonymous": true` must be in the file for Python to accept calls without a
  bearer token. This port has no bearer tokens and ignores the setting.

## Benchmark

Run on one machine (Apple M4, 10 cores), with both gateways on localhost reading
`bench/config.json` and forwarding to `bench-backend`, a fixed-response server in this
crate, so the backend is never the slow part.

- **Python**: Python 3.13.18, `python -m app.run_server`, which is what the container runs:
  uvicorn with one worker process.
- **Laravel Rust**: Rust 1.100.1, laravel-rust 0.3.0, `cargo build --release`, one process, all cores.
- **Load**: `ab` with keep-alive, 300 warm-up requests, then 5,000 (Python) or 50,000
  (Rust) measured requests. No request failed on either side.

| Request | Concurrency | Python req/s | Rust req/s | Faster | Python p50 / p99 | Rust p50 / p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Refused, no key (401) | 1 | 2,428 | 34,436 | 14x | 0 / 0 ms | 0 / 0 ms |
| Refused, no key | 10 | 3,971 | 109,982 | 28x | 2 / 4 ms | 0 / 0 ms |
| Refused, no key | 50 | 4,488 | 126,013 | 28x | 11 / 17 ms | 0 / 1 ms |
| `return-response` | 1 | 1,766 | 27,301 | 15x | 0 / 2 ms | 0 / 0 ms |
| `return-response` | 10 | 2,704 | 85,053 | 31x | 3 / 10 ms | 0 / 0 ms |
| `return-response` | 50 | 3,554 | 133,980 | 38x | 14 / 24 ms | 0 / 1 ms |
| Forwarded, open API | 1 | 737 | 11,067 | 15x | 1 / 5 ms | 0 / 0 ms |
| Forwarded, open API | 10 | 450 | 45,181 | 100x | 19 / 77 ms | 0 / 0 ms |
| Forwarded, open API | 50 | 616 | 54,992 | 89x | 61 / 309 ms | 1 / 2 ms |
| Forwarded, key and policies | 1 | 436 | 15,431 | 35x | 2 / 6 ms | 0 / 0 ms |
| Forwarded, key and policies | 10 | 710 | 51,283 | 72x | 14 / 30 ms | 0 / 0 ms |
| Forwarded, key and policies | 50 | 662 | 53,656 | 81x | 59 / 260 ms | 1 / 2 ms |

| | Python | Laravel Rust |
| --- | ---: | ---: |
| Boot to first response, as a process | 813 ms | 49 ms |
| Memory after boot | 111 MB | 18 MB |
| Container image | 208 MB | 90 MB |
| Container start to first response | 0.9 to 1.5 s | 0.15 to 0.2 s |
| Container memory after start | 66 MB | 6 MB |
| Image build with dependencies cached | not measured | 37 s |
| Image build from nothing | not measured | 1 min 41 s |

How to read these:

- The Python figures are one core. Python serves requests on one thread, and the
  container runs one worker. The Rust figures use every core, so the concurrency 1 rows
  are the closest thing to a per-core comparison: 14 to 35 times.
- `ab` is one thread. Above about 100,000 requests a second it is the limit, so the top
  Rust figures are a floor.
- The Python gateway does more for each request than this port: it builds a policy
  context, records trace entries, logs a line for each request and checks features this
  port does not have. Part of the gap is that work, not the language. A full port would
  be slower than this one.
- Nobody calls a local simulator 50,000 times a second. What a user would feel is the
  Python p99 of 260 to 309 ms on forwarded calls at concurrency 50, against 2 ms.

To repeat it, from this directory:

```shell
./target/release/bench-backend 3120 &
./target/release/apim-gateway serve --port 3122 &
(cd .. && APIM_CONFIG_PATH=laravel-rust/bench/config.json PORT=3121 uv run python -m app.run_server) &

bench/parity.sh --execute http://127.0.0.1:3121 http://127.0.0.1:3122
bench/run.sh --execute http://127.0.0.1:3121 http://127.0.0.1:3122
```

## Code size

The port is 478 lines of Rust, plus 54 lines of tests.

The eleven parity requests execute 6,877 Python statements in 71 files under `app/`
(measured with `coverage`, which also counts each module's imports and definitions). That
is not the size of an equal Python slice, because the Python code carries features on
those paths that this port leaves out. The whole of `app/` is 36,397 lines.

The two largest parts of the Python gateway have no counterpart here:

- Policy expressions: `app/apim_expr*.py` and `app/policy_expr_types.py` are 2,800 lines
  that translate and run C# expressions. Rust has no `eval`, so a port needs its own
  C# expression parser and interpreter, which is likely more code than Python needs.
- Policies: `app/policy.py` is 7,197 lines for about 60 elements. This port has five, in
  100 lines, without expressions.

## What the port showed about the framework

- What Laravel gave for free: the server, the HTTP client with connection reuse, the
  rate limiter, the service container that holds the loaded configuration, logging,
  `.env` handling, and a test client with a fake for outbound HTTP. The Python gateway
  gets the same from FastAPI, uvicorn, HTTPX and pytest.
- What it did not help with: a gateway's routes come from a configuration file, so
  Laravel's router is one catch-all route and the matching is written by hand. Policies,
  subscriptions and APIM's error bodies are the simulator's own, in any framework.
- Laravel's database models, sessions, authentication, queues, mail and Inertia are not
  used. The gateway has no database.
- In production Laravel answers `400` to any `Host` other than the one in `APP_URL`. A
  gateway serves whatever host it is published on, so `src/app.rs` turns that check off.
  Laravel also adds `x-frame-options`, `x-content-type-options` and `x-request-id` to
  every response, which a live APIM does not send.
- Laravel has no way to read the raw query pairs without a typed struct, so the handler
  splits the query string itself.
- `roxmltree` parses the policy XML. Terraform sends policy XML with unescaped `&&` and
  `<` inside expressions (`app/policy_rawxml.py`), which a strict XML parser refuses, so
  a real port needs that pre-pass too.
- The skeleton was written by hand from the docs bundled in the crate, because the
  `laravel` CLI was not installed. A generated application may be laid out differently.
- Laravel Rust is a 0.x beta and says its APIs may change before 1.0.
