# Core reusable policy fragments

Run one shared gateway where the platform team publishes policy fragments
and each API team switches them on, off, or tunes them, without copying policy
XML between APIs.

| Fragment | Section | What it does |
| --- | --- | --- |
| [`core-rate-limit`](fragments/core-rate-limit.xml) | inbound | Call-count limit per subscription and API: 429 with `Retry-After` when exceeded |
| [`core-token-budget-check`](fragments/core-token-budget-check.xml) | inbound | Refuses model calls once the caller's token budget for the hour, day or month is spent: 403 |
| [`core-token-budget-record`](fragments/core-token-budget-record.xml) | outbound | Reads the token usage the model reports and adds it to the caller's budget |
| [`core-pii`](fragments/core-pii.xml) | inbound | Finds personal data with Azure AI Language, then redacts it (the default), refuses the request with 403, or only records it |
| [`core-content-safety`](fragments/core-content-safety.xml) | inbound or outbound | Screens prompts, or completions, with Azure AI Content Safety through `llm-content-safety`: 403 when blocked |

Azure API Management fragments take no parameters. These fragments use the
usual convention instead: each one reads context variables that the including
policy sets first, and falls back to platform defaults kept in named values.

## How a setting is chosen

For each setting, the fragment uses the first value it finds:

1. A context variable set before the fragment runs, such as
   `<set-variable name="core-rate-limit-calls" value="@(3)" />`.
2. The platform default named value, such as `{{core-rate-limit-default-calls}}`.

The platform team changes a default for every API by updating one named value.
An API team overrides it for one API with one `set-variable`. To turn a
fragment off for every API, set its `*-enabled` named value to `false`.

When the fragment is included at global scope, an API overrides it by setting
the variable *before* `<base />`, because `<base />` is where the global policy
runs:

```xml
<inbound>
  <set-variable name="core-rate-limit-enabled" value="false" />
  <base />
</inbound>
```

Every setting is listed in a comment at the top of its fragment file.

## What the example configures

[apim.json](apim.json) loads the fragments from [fragments/](fragments)
with `policy_fragments_directory`. The global policy includes `core-rate-limit`
for every API:

| API | Path | Fragment settings | Result |
| --- | --- | --- | --- |
| `orders` | `/orders/health` | `core-rate-limit-calls` = 3 | The fourth call in a minute returns 429 |
| `internal` | `/internal/health` | `core-rate-limit-enabled` = `false` | No limit; no `x-ratelimit-remaining` header |
| `chat` | `/chat/chat/completions`, `/chat/responses`, `/chat/messages` | Global rate-limit default (60 a minute), `core-token-budget-limit` = 100 tokens a day | `x-token-budget-remaining` on each response; 403 once 100 tokens are spent |
| `assistant` | `/assistant/chat/completions` | `core-pii` then `core-content-safety` inbound, `core-content-safety` outbound, platform defaults | Email addresses and other personal data reach the model as `*`; harmful prompts, prompt attacks and harmful completions return 403 |

Subscription keys `team-alpha-key` and `team-beta-key` have separate counters.

## Using none, one or several of a fragment

### None: a gateway without responsible-AI fragments

To ship a gateway with no personal-data or content-safety filtering, leave out
all of these:

- the files `fragments/core-pii.xml` and `fragments/core-content-safety.xml`
- every `core-pii-*` and `core-content-safety-*` named value
- the `content-safety` backend, and any API that includes those fragments

The gateway loads and the rate-limit and token-budget fragments work as before.
If you leave a fragment file in the directory without its named values, the
gateway refuses to load it:

```text
unknown named value referenced by policy: core-content-safety-backend-id, ...
```

Every `{{...}}` in every loaded fragment must name a configured value, so
removing a fragment means removing its file, not only its named values. Azure
also rejects a fragment that references a missing named value.

The backend is different. `core-content-safety` names its backend through a
policy expression, so the gateway cannot check it when it loads. If you remove
the `content-safety` backend but keep an API that includes the fragment, the
gateway loads, lets you delete the backend, and answers 500 on each request to
that API. A policy that names a backend literally, such as
`<set-backend-service backend-id="content-safety" />`, is checked at load.

### Several: include a fragment twice with different settings

Each include reads the variables as they are at that point, so set the
settings again before the second include.

**Two rate limits.** Set `core-rate-limit-key` as well as the call count, or
both includes share one counter and one call spends two of the allowed calls:

```xml
<set-variable name="core-rate-limit-calls" value="@(3)" />
<include-fragment fragment-id="core-rate-limit" />
<set-variable name="core-rate-limit-calls" value="@(4)" />
<set-variable name="core-rate-limit-key" value="shared-across-subscriptions" />
<include-fragment fragment-id="core-rate-limit" />
```

Result: each subscription is held to 3 calls a minute, and all subscriptions
together to 4. The shared limit can refuse a subscription that is under its own.

**Two content-safety passes.** Set the backend and the threshold before each
include. Each pass calls its own backend and applies its own threshold, and a
blocked first pass means the second backend is not called:

```xml
<set-variable name="core-content-safety-backend" value="safety-general" />
<set-variable name="core-content-safety-threshold" value="@(4)" />
<include-fragment fragment-id="core-content-safety" />
<set-variable name="core-content-safety-backend" value="safety-strict" />
<set-variable name="core-content-safety-threshold" value="@(2)" />
<include-fragment fragment-id="core-content-safety" />
```

**Two token budgets in one section do not work.** The simulator answers 500
`cache-lookup-value can be used only once per section` on the second
`core-token-budget-check`. Microsoft documents `cache-lookup-value` and
`cache-store-value` as usable once per policy section, so Azure refuses it as
well. Use one budget period per API, each with its own
`core-token-budget-key`.

## Personal data and content safety

`core-pii` and `core-content-safety` call Azure AI services, configured by
named values:

| Named value | Example value | Used by |
| --- | --- | --- |
| `core-pii-language-endpoint` | `https://<language-resource>.cognitiveservices.azure.com` | `core-pii` |
| `core-pii-api-version` | `2026-05-01` | `core-pii` |
| `core-pii-language-key` | the Language resource key, as a secret or Key Vault named value | `core-pii` |
| `core-content-safety-backend-id` | an APIM backend for `https://<content-safety-resource>.cognitiveservices.azure.com` | `core-content-safety` |

Choose what `core-pii` does with `core-pii-action` (or the platform default
`core-pii-default-action`):

| Action | Result |
| --- | --- |
| `redact` (default) | The request body is replaced by the service's `redactedText`. Each entity's characters become `*`, so the body keeps its length and stays valid JSON |
| `block` | 403 `Request contains personal data.` when any entity is found |
| `detect` | The request is unchanged; `core-pii-entity-count` records what was found |

Limit detection to some categories with `core-pii-categories`, for example
`Email,PhoneNumber`, or leave the default `all`.

Include `core-pii` before `core-content-safety`, so the Content Safety service
never receives the personal data either.

Behaviour to plan for:

- **The whole body is one document.** `core-pii` sends the raw request body to
  the Language service, so JSON field names are scanned too. The service limits
  document size; check the
  [Language service limits](https://learn.microsoft.com/en-us/azure/ai-services/language-service/concepts/data-limits)
  for your prompt sizes.
- **Failing calls refuse the request.** If the Language call fails or times out,
  or the service reports it could not process the body (an oversized body is
  reported this way, with status 200 and no document), `core-pii` answers 503
  instead of forwarding unchecked personal data.
- **Key or managed identity.** The fragment sends the key in
  `Ocp-Apim-Subscription-Key`. To use the gateway's managed identity instead,
  replace that header with
  `<authentication-managed-identity resource="https://cognitiveservices.azure.com" />`
  inside `send-request`, and grant the identity the Cognitive Services User role.
  For a working keyless pairing with the AI Foundry simulator, see
  [Go keyless](../ai-gateway/README.md#go-keyless).
- **Content Safety 403 body.** Microsoft documents the 403 status but not the
  body. The simulator's body is its own.
- **Local Language endpoint.** The sibling
  [aifoundry-simulator](https://github.com/nickromney/aifoundry-simulator)
  serves Content Safety and, from its Language PII release, PII detection at
  `/language/:analyze-text`. Its detectors are deterministic patterns, so they
  find fewer formats than Azure. Use `[simulate:pii=Person:Jane Doe]` in a
  prompt to force a Person entity.

## Check the behaviour with the tests

The tests load this example config and its fragment files, and call the
gateway in-process with mock model, Content Safety and Language services:

```bash
uv run --extra dev pytest tests/test_core_policy_fragments.py
```

All tests should pass.

## Run it in Docker

Docker Compose must be able to reach a running Docker Engine. This uses the AI
gateway stack, which supplies the mock model backend:

```bash
docker compose version && docker info >/dev/null
```

```bash
STACK_SLOT=7 AI_APIM_CONFIG_PATH=/app/examples/policy-fragments/apim.json make up-ai
```

Slot 7 publishes the gateway on port 8700, so it leaves a stack on port 8000
alone.

Call the chat API four times through slot 7's published port. Each mock
completion reports 34 tokens, so `x-token-budget-remaining` reads 66, 32, then
0, and the fourth call returns 403:

```bash
for i in 1 2 3 4; do
  curl -s -o /dev/null -D - -X POST http://127.0.0.1:8700/chat/chat/completions \
    -H 'Ocp-Apim-Subscription-Key: team-alpha-key' -H 'Content-Type: application/json' \
    -d '{"model":"gpt-demo","messages":[{"role":"user","content":"hi"}]}' \
    | grep -iE '^HTTP|x-token-budget-remaining'
done
```

Stop the stack with `STACK_SLOT=7 make down`.

## Run the assistant against the AI Foundry simulator

The Docker example above answers with a mock model. This one sends the
assistant's calls to the
[aifoundry-simulator](https://github.com/nickromney/aifoundry-simulator), which
serves the model deployment, Content Safety and Language PII detection, so one
request exercises the whole chain: gateway, `core-rate-limit`, `core-pii`,
`core-content-safety`, a Foundry model, then `core-content-safety` again on the
completion. [apim.foundry.json](apim.foundry.json) loads the same
[fragments/](fragments) and adds these APIs, each at
`/<path>/deployments/{deploymentId}/chat/completions`:

| API path | What it shows |
| --- | --- |
| `assistant` | `core-pii`, then `core-content-safety` inbound, `core-content-safety` outbound, platform defaults |
| `assistant-screen-output` | Admits prompts up to severity 4 (threshold 6) but refuses completions at severity 4 (threshold 4) |
| `assistant-cs-unreachable`, `assistant-cs-bad-key` | `core-content-safety-backend` points at a dead port, or at a backend with a key Foundry rejects |

The gateway adds the Foundry key (`local-foundry-key-alpha`, the demo key from
the Foundry simulator's own config); callers send only their APIM subscription
key.

Docker Compose must reach a running Docker Engine. Check that, then start the
Foundry simulator from your own checkout of it. That creates the `aifoundry`
Docker network the gateway joins:

```bash
docker compose version && docker info >/dev/null
```

```bash
make up    # run in your aifoundry-simulator checkout
```

Check that the Foundry simulator answers on port 8020 before you start the
gateway:

```bash
curl -s http://127.0.0.1:8020/foundry/health
```

The reply is `{"status":"ok","service":"aifoundry-simulator","version":"0.1.0"}`.
Then, from this repository, start the gateway in slot 7 (published on port 8700)
and run the smoke:

```bash
make -C examples/policy-fragments up-foundry STACK_SLOT=7
make -C examples/policy-fragments smoke-foundry STACK_SLOT=7
```

The smoke calls only `http://127.0.0.1:8700` and prints one line per check. All
seven should read `PASS`, ending in `7/7 checks passed`:

| Check | Result to expect |
| --- | --- |
| a | A clean prompt returns 200 with a Foundry completion (`x-ms-region: local-simulator`) |
| b | A prompt with an email address reaches the model as a run of `*`: Foundry's echo shows what it received |
| c | A harmful prompt (`[simulate:violence=6]`) returns 403 and the trace has no `forward-request` step |
| d | A prompt attack returns 403 with reason `prompt-attack` from `text:shieldPrompt` |
| e | On `assistant-screen-output`, a severity-4 prompt reaches the model and its completion returns 403 from the outbound pass |
| f | With the Language endpoint unreachable the gateway returns 503; with Content Safety unreachable or rejecting its key it returns 500. No prompt reaches the model |
| g | `x-ratelimit-remaining` counts down, so the global `core-rate-limit` ran |

Behaviour to know about:

- **Completions echo the prompt.** The Foundry simulator answers by repeating
  the prompt, so on `assistant` a harmful completion always follows a harmful
  prompt that the inbound pass already refused. Check e therefore uses
  `assistant-screen-output`, which admits the prompt and screens the completion.
  The simulator's `[simulate:output-violence=n]` directive does not help: it only
  acts inside its own model filter, not on the standalone Content Safety calls.
- **Content Safety failures answer 500, not 503.** `llm-content-safety` reports
  an unreachable or rejecting service as a gateway error, while `core-pii`
  answers 503.
- **Check f changes a named value for a moment.** It sets
  `core-pii-language-endpoint` to a dead port through the management API, then
  restores it.
- The smoke counts calls per API, with a limit of 60 a minute.

Stop both stacks when you finish:

```bash
make -C examples/policy-fragments down-foundry STACK_SLOT=7
make down    # run in your aifoundry-simulator checkout
```

## Keeping fragments as files

Set `policy_fragments_directory` in a gateway config to load every fragment in
that directory. The path is relative to the config file. Two layouts work:

- `<fragment-id>.xml`, as in this example
- `<fragment-id>/policy.xml`, the layout the APIOps extractor writes for
  `policyFragments/`

A fragment ID defined both inline in `policy_fragments` and as a file is an
error.

## Behaviour to plan for in Azure

- **The token budget check may not publish as a fragment.** Microsoft's
  [`cache-lookup-value` reference](https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-value-policy)
  says the policy is not supported inside a policy fragment, and
  `core-token-budget-check` uses it. The simulator accepts it. Until the
  [Azure parity lab](../azure-validation/README.md) has replayed the token
  budget cases, plan to paste the check into the API policy, or use
  `llm-token-limit` with a `token-quota`.
- **The token budget is soft.** The check runs before the model call, and the
  usage is added afterwards. Calls that start while budget remains can
  overspend it, as the second call in the example does.
- **Use an external cache for budgets.** The built-in APIM cache belongs to
  each gateway unit and region. With more than one unit, each holds its own
  count. Configure an external Redis-compatible cache so every unit reads one
  budget. The simulator keeps one in-memory cache.
- **Streamed responses are not metered.** `core-token-budget-record` only reads
  JSON bodies. To meter streams, use `llm-token-limit`, or read the final
  usage chunk that `stream_options.include_usage` adds.
- **Counters are shared by key.** `rate-limit-by-key` counters with the same
  key are shared across every API that uses that key. The default key includes
  the API ID to keep APIs apart; set `core-rate-limit-key` to share one limit
  across APIs on purpose.
- **Policy XML formats.** These files escape `<`, `>` and `"` inside policy
  expressions (`&lt;JObject&gt;`, `&quot;`), so they are valid XML. The
  [Azure parity lab](../azure-validation/README.md) publishes them as they are.
  The simulator cannot read policies that leave those characters unescaped,
  as the Azure portal allows.
