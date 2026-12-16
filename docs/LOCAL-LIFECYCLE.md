# The cheap local test loop and state lifecycle

The default examples run on your Docker host without an Azure account or Azure resource charges. They still use local CPU, memory and disk. `make up` starts the gateway, which also serves the developer portal and operator console, and a mock backend. Add OIDC or telemetry when the test needs them.

## Reuse the running stack

```bash
make up
curl -i http://localhost:8000/api/echo
```

The `make up` targets request a build. Once images exist, starting the core stack without requesting another build uses:

```bash
docker compose -f compose.yml -f compose.public.yml up -d
```

This command is for the default core stack. When using `STACK_SLOT`, alternate overlays or an example Makefile, keep the same project name, environment and Compose files used to start that stack. `make -n up` prints the corresponding command without running it.

Edit APIs and policies in the console, make requests through the gateway, and inspect traces. Management writes take effect in the running process, so this loop does not need a container rebuild. Changes to Python code, bundled assets or baked-in example source files do need a rebuild.

## What survives?

| State | Default location | Lifecycle |
| --- | --- | --- |
| Initial fixture | `APIM_CONFIG_SOURCE_PATH`, baked into the image | Seeds a missing runtime file at startup; rebuilding incorporates fixture edits |
| Management changes, subscriptions, portal customization | `APIM_CONFIG_PATH`, normally `/tmp/apim-config.json` | Written to the running container's `tmpfs`; lost on container stop/restart or replacement |
| Request traces, policy caches, runtime counters and [fault rules](FAULT-INJECTION.md) | Process memory | Lost when the process restarts, or on [a reset](#reset-without-a-restart) |
| Keycloak accounts and provider state | `keycloak-data` named volume in OIDC overlays | Survives container recreation and ordinary `make down` |
| LGTM telemetry state | Named volumes in OTEL overlays | Survives ordinary `make down`; inspect the chosen overlay for its volumes |

The startup helper [run_server.py](../app/run_server.py) seeds only when the runtime file is absent. A process restart while the same filesystem remains mounted can reuse that file; Docker stopping the container unmounts its `tmpfs`. A configured persistent writable location has different behaviour. See [compose.yml](../compose.yml) and [the OIDC overlay](../compose.oidc.yml).

## Save edits before stopping

For the default core stack, read the runtime document out of the container. `docker compose cp` cannot read a `tmpfs`, so run a short Python command inside the container instead:

```bash
umask 077
mkdir -p .run
docker compose -f compose.yml -f compose.public.yml exec -T apim-simulator \
  python -c 'import sys; sys.stdout.write(open("/tmp/apim-config.json").read())' > .run/saved-apim-config.json
```

The document can contain credentials, subscription keys and resolved named values. `.run/` is gitignored; keep this backup local. Alternate examples use different runtime paths. This is a config backup, not a backup of traces, counters, backend data or provider volumes.

## Start again from the saved file

After the container is replaced, write the saved file back over the runtime document and ask the running gateway to read it:

```bash
docker compose -f compose.yml -f compose.public.yml exec -T apim-simulator \
  python -c 'import sys; open("/tmp/apim-config.json", "w").write(sys.stdin.read())' < .run/saved-apim-config.json
curl -s -X POST -H "Authorization: Bearer $APIM_BEARER_TOKEN" http://localhost:8000/apim/reload
```

Expect `{"status":"reloaded", ...}` with the routes, products and subscriptions you saved. The saved file replaces everything the gateway holds, so edits made since you saved it are gone. [Put your own API behind the gateway](YOUR-OWN-API.md#8-save-your-work-and-start-again-from-it) runs the whole cycle. To seed every start from the file instead, supply it as `APIM_CONFIG_SOURCE_PATH` at a readable container path using a local Compose bind mount; preserve any environment placeholders and backend service names the saved configuration expects.

## Reset without a restart

Between tests, one call puts a running gateway back where it started. It needs the management API enabled and a bearer token for a service-wide `contributor`:

```bash
curl -sS -X POST http://localhost:8000/apim/management/reset \
  -H "Authorization: Bearer $APIM_BEARER_TOKEN"
```

`uv run apimsim reset --yes` sends the same request. Expect `200` and a summary:

```json
{
  "status": "reset",
  "config": {"baseline": "process_start", "persisted": true, "apis": 1, "routes": 2, "products": 1, "subscriptions": 1, "backends": 0},
  "cleared": {"traces": 3, "monitoring_records": 7, "cache_entries": 2, "rate_limit_counters": 1, "quota_counters": 0, "backend_health_entries": 2, "notifications": 0, "fault_rules": 1},
  "kept": ["signing_keys", "debug_credentials", "security_audit_events", "otel_metrics"]
}
```

The baseline is the configuration the gateway process loaded when it started. Every management edit since then is undone, and so is a file edit picked up by `/apim/reload` or the file watcher. When `APIM_CONFIG_PATH` is set the baseline is written back to that file (`persisted: true`), so a later reload does not bring the edits back; the file is rewritten in the simulator's own JSON layout, as after any management write. Without `APIM_CONFIG_PATH` only the running process changes.

The baseline is not re-read from `APIM_CONFIG_SOURCE_PATH`. In the default stacks the two are the same thing, because the runtime file is seeded from the fixture at each container start. If the runtime file is on a persistent volume and already held edits when the process started, those edits are part of the baseline; recreate the container or delete the file to go back to the fixture.

`cleared` counts what was emptied: traces, the request, activity, resource-log, alert and telemetry records, response and policy caches, rate-limit and quota counters, backend circuit-breaker and pool-rotation state, the notification outbox and [fault rules](FAULT-INJECTION.md). The reset request itself is the first entry in the fresh activity log.

`kept` lists what a reset deliberately leaves alone:

- the token signing keys, so the bearer token that called reset keeps working
- debug credentials from `listDebugCredentials`, which stay valid until they expire
- the security audit store on disk
- OpenTelemetry counters and anything already exported

A reset is applied as one management write. If that write is refused, for example because a delete lock protects a resource created since the process started, the answer is the refusal (`409`) and nothing is cleared. A self-hosted gateway answers `405`, as it does for every management write: its configuration comes from the instance it pulls from.

## Reset deliberately

To reset the default core gateway's temporary config and process state by replacing the container, without removing named provider/telemetry volumes:

```bash
docker compose -f compose.yml -f compose.public.yml \
  up -d --force-recreate --no-deps apim-simulator
```

This discards unsaved management edits and reseeds from the fixture in the existing image. Rebuild first if that fixture changed on disk. It leaves the mock backend running. It is not a reset of every example or backend database.

Use the lifecycle commands for the chosen example when you need a broader reset. Adding `--volumes` to `docker compose down` also deletes that project's declared named volumes: use it only when you intend to discard that stack's provider or telemetry data. Avoid host-wide volume pruning for a local test reset.

## Network expectations

Initial builds and installs can contact image registries, Python/npm registries and upstream tooling. Docker Hardened Images may require registry authentication. With images built and local containers running, the basic fixture's request path is local; the bundled Scalar client needs no CDN. A configured remote backend, OIDC discovery URL, callout or telemetry exporter can still make outbound calls. `sslip.io` names also depend on DNS unless a local mapping is available. Local-first does not imply network isolation.
