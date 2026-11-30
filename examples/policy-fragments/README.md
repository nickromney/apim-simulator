# Core reusable policy fragments

Run one shared gateway where the platform team publishes policy fragments
and each API team switches them on, off, or tunes them, without copying policy
XML between APIs.

| Fragment | Section | What it does |
| --- | --- | --- |
| [`core-rate-limit`](fragments/core-rate-limit.xml) | inbound | Call-count limit per subscription and API: 429 with `Retry-After` when exceeded |
| [`core-token-limit`](fragments/core-token-limit.xml) | inbound | Token quota per subscription and API for the hour, day, week, month or year, through `llm-token-limit`: 403 with `Retry-After` when spent, `x-token-quota-remaining` and `x-tokens-consumed` on allowed calls |
| [`core-pii`](fragments/core-pii.xml) | inbound | Finds personal data with Azure AI Language, then redacts it (the default), refuses the request with 403, or only records it |
| [`core-content-safety`](fragments/core-content-safety.xml) | inbound or outbound | Screens prompts, or completions, with Azure AI Content Safety through `llm-content-safety`: 403 when blocked |
| [`core-semantic-cache-lookup`](fragments/core-semantic-cache-lookup.xml) | inbound | Answers a repeated or similar prompt from a semantic cache, per caller and API, without calling the model, through `llm-semantic-cache-lookup` |
| [`core-semantic-cache-store`](fragments/core-semantic-cache-store.xml) | outbound | Saves 200 model answers for the lookup to serve; does nothing when the lookup did not run, through `llm-semantic-cache-store` |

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
| `chat` | `/chat/chat/completions`, `/chat/responses`, `/chat/messages` | Global rate-limit default (60 a minute), `core-token-limit-quota` = 100 tokens, default period `Daily` | `x-token-quota-remaining` and `x-tokens-consumed` on each response; 403 once 100 tokens are spent |
| `assistant` | `/assistant/chat/completions` | `core-pii` then `core-content-safety` inbound, `core-content-safety` outbound, platform defaults | Email addresses and other personal data reach the model as `*`; harmful prompts, prompt attacks and harmful completions return 403 |
| `cached-assistant` | `/cached-assistant/chat/completions` | `core-pii`, `core-content-safety`, then `core-semantic-cache-lookup` inbound; `core-content-safety`, then `core-semantic-cache-store` outbound | A repeated prompt is answered from the cache without a model call; another subscription misses; refused prompts never reach the embeddings service |

Subscription keys `team-alpha-key` and `team-beta-key` have separate counters.

## Using none, one or several of a fragment

### None: a gateway without responsible-AI fragments

To ship a gateway with no personal-data or content-safety filtering, leave out
all of these:

- the files `fragments/core-pii.xml` and `fragments/core-content-safety.xml`
- every `core-pii-*` and `core-content-safety-*` named value
- the `content-safety` backend, and any API that includes those fragments
  (`assistant` and `cached-assistant` in this example)

The gateway loads and the rate-limit and token-limit fragments work as before.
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

**Two token quotas.** Set the quota and the period before each include. The
period is part of the counter key, so each include counts in its own counter
without a `core-token-limit-key`:

```xml
<set-variable name="core-token-limit-quota" value="@(100000)" />
<set-variable name="core-token-limit-period" value="Hourly" />
<include-fragment fragment-id="core-token-limit" />
<set-variable name="core-token-limit-quota" value="@(1000000)" />
<set-variable name="core-token-limit-period" value="Monthly" />
<include-fragment fragment-id="core-token-limit" />
```

Result: both quotas count every call, and whichever is spent first refuses with
403. The tests use 100 and 150 tokens, 60 tokens a call: the hourly quota
refuses the third call, and in the next hour the monthly quota, which counted
the first hour, refuses the call after the next. Give each include its own
period. Both includes write `x-token-quota-remaining` and `x-tokens-consumed`;
the simulator returns the values from the include that runs last.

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

## Cache model answers

Answer a repeated or reworded prompt from a cache, so the model is not called
again. Include `core-semantic-cache-lookup` in the inbound section and
`core-semantic-cache-store` in the outbound section. They wrap
`llm-semantic-cache-lookup` and `llm-semantic-cache-store`. Plain `cache-lookup`
cannot do this: Microsoft's reference says it only serves GET requests and is
not supported inside a policy fragment.

The `cached-assistant` API in [apim.json](apim.json) (and
[apim.foundry.json](apim.foundry.json)) shows the order:

```xml
<inbound>
  <base />
  <include-fragment fragment-id="core-pii" />
  <include-fragment fragment-id="core-content-safety" />
  <include-fragment fragment-id="core-semantic-cache-lookup" />
</inbound>
<outbound>
  <base />
  <include-fragment fragment-id="core-content-safety" />
  <include-fragment fragment-id="core-semantic-cache-store" />
</outbound>
```

The order matters, and each part is tested:

- **Lookup after `core-content-safety`.** A prompt that would be refused is
  refused before any embeddings call, so the embeddings service never sees it.
  With the lookup first, a harmful prompt that is close to a cached one is
  answered from the cache instead.
- **Lookup after `core-pii`.** The text sent to the embeddings service has the
  personal data redacted, and so does what is stored. With the lookup first,
  the embeddings service receives the email address.
- **Store after the outbound `core-content-safety`.** A completion that the
  outbound pass refuses is never stored, so the next identical prompt reaches
  the model again. With the store first, the refused completion is cached.

Result to expect: the second identical prompt returns the first answer without
a model call. The simulator marks a hit with `x-apim-semantic-cache: hit` (a
local header, not an Azure one). The same prompt from another subscription, or
on another API, misses, because the cache partition defaults to the
subscription ID (or caller IP) plus the API ID. A non-200 answer and a streamed
request are not cached.

| Setting | Set by | Default |
| --- | --- | --- |
| `core-semantic-cache-enabled` | context variable, or named value of the same name | `true` |
| `core-semantic-cache-vary-by` | context variable: the partition | `<subscription id or caller IP>:<API id>` |
| `core-semantic-cache-duration` | context variable, seconds | `{{core-semantic-cache-default-duration}}` |
| `core-semantic-cache-score-threshold` | named value only | `0.05` |
| `core-semantic-cache-embeddings-backend-id` | named value only | `foundry-embeddings` |
| `core-semantic-cache-ignore-system-messages` | named value only | `true` |

The last three are named values only. Microsoft's lookup reference lists
policy expressions as allowed for `<vary-by>` but does not say they are
allowed for the attributes, so the fragment writes the named values into the
attributes as literals. The store reference does allow expressions for
`duration`, so that one is a context variable. To share answers across
subscriptions on purpose, set the same `core-semantic-cache-vary-by` before the
lookup include. Microsoft's usage notes recommend vary-by values that identify
users or groups, to control cross-user access to cache entries.

The score threshold is a distance: lower is stricter. Microsoft suggests
starting low, such as 0.05, and warns that values above 0.2 may mismatch
prompts. The Foundry simulator's embeddings are lexical, so thresholds tuned
there say little about real embedding models.

Because the backend ID is a plain named value, the gateway checks it when it
loads. If `core-semantic-cache-embeddings-backend-id` names a backend that does
not exist, the gateway refuses to start:

```text
unknown backend referenced by policy: no-such-embeddings
```

The fragment does nothing when `core-semantic-cache-enabled` is `false`, for
one API or for every API. The store runs only when the lookup did.

To ship a gateway without semantic caching, leave out the two fragment files,
every `core-semantic-cache-*` named value, the `foundry-embeddings` backend and
any API that includes the fragments. The gateway loads and serves as before.
Leave the files in the directory without their named values and the gateway
refuses to load them, with `unknown named value referenced by policy:
core-semantic-cache-...`.

Where the simulator differs from what Microsoft documents:

- Microsoft documents `llm-semantic-cache-lookup` as usable once per policy
  section. The simulator accepts two `core-semantic-cache-lookup` includes in
  one section, so Azure may refuse a policy that the simulator runs.
- The store reference lists a `cache-response` attribute. The simulator rejects
  it, so the fragment leaves it out. Microsoft documents that without it only
  200 responses are cached.
- The simulator keeps the cache in gateway memory. A restart or a configuration
  reload empties it.
- The simulator does not cache streamed requests. They skip the lookup.

Neither Microsoft page mentions policy fragments, and none of this has been run
against real Azure.

## Check the behaviour with the tests

The tests load this example config and its fragment files, and call the
gateway in-process with mock model, Content Safety, Language and embeddings
services:

```bash
uv run --extra dev pytest tests/test_core_policy_fragments.py tests/test_core_semantic_cache_fragments.py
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
completion reports 34 tokens against the API's 100-token quota, so
`x-token-quota-remaining` reads 66, 32, then 0 (`x-tokens-consumed` reads 34), and the fourth call returns 403
with no quota headers. The third call starts with 32 tokens left and takes
the count to 102, which shows the overshoot described below:

```bash
for i in 1 2 3 4; do
  curl -s -o /dev/null -D - -X POST http://127.0.0.1:8700/chat/chat/completions \
    -H 'Ocp-Apim-Subscription-Key: team-alpha-key' -H 'Content-Type: application/json' \
    -d '{"model":"gpt-demo","messages":[{"role":"user","content":"hi"}]}' \
    | grep -iE '^HTTP|x-token-quota-remaining|x-tokens-consumed'
done
```

The counter lives in the gateway's memory and the quota is for the day. To
repeat the loop, use `team-beta-key`, which has its own counter, or restart the
stack.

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
| `cached-assistant` | The `assistant` screens, then `core-semantic-cache-lookup` inbound and `core-semantic-cache-store` after the outbound screen; embeddings come from Foundry's `text-embedding-demo` |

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
eight should read `PASS`, ending in `8/8 checks passed`:

| Check | Result to expect |
| --- | --- |
| a | A clean prompt returns 200 with a Foundry completion (`x-ms-region: local-simulator`) |
| b | A prompt with an email address reaches the model as a run of `*`: Foundry's echo shows what it received |
| c | A harmful prompt (`[simulate:violence=6]`) returns 403 and the trace has no `forward-request` step |
| d | A prompt attack returns 403 with reason `prompt-attack` from `text:shieldPrompt` |
| e | On `assistant-screen-output`, a severity-4 prompt reaches the model and its completion returns 403 from the outbound pass |
| f | With the Language endpoint unreachable the gateway returns 503; with Content Safety unreachable or rejecting its key it returns 500. No prompt reaches the model |
| g | `x-ratelimit-remaining` counts down, so the global `core-rate-limit` ran |
| h | On `cached-assistant`, the second identical prompt is a hit with the first answer's completion ID and no `forward-request` step; `team-beta` misses; a harmful prompt returns 403 and the trace has no `llm-semantic-cache-lookup` step |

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

- **`llm-token-limit` in a fragment is not yet proven in Azure.** Microsoft's
  [`llm-token-limit` reference](https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy)
  lists the policy for the inbound section and says it can be used more than
  once per policy definition; it does not mention fragments. The simulator
  accepts it. The [Azure parity lab](../azure-validation/README.md) has cases that
  publish `core-token-limit`, but none has run against Azure.
- **Tokens are counted per gateway.** The reference says the counter belongs to
  one gateway and is not aggregated across an instance's gateways.
- **Counts are estimates in places, and a quota can be overshot.** With
  `core-token-limit-estimate-prompt-tokens` set to `false` the policy takes
  actual usage from the response, so a call that starts while quota remains can
  take it past the quota, as the second call in the example does. Later calls
  are refused. Concurrent calls that start before usage is known can overshoot
  further. Set the named value to `true` to count the estimated prompt first and
  refuse a call that would not fit. For a streamed response the reference says
  tokens are estimated; the simulator uses the usage chunk the stream carries
  (`stream_options.include_usage`) and estimates when there is none.
- **One counter per key, across scopes.** The reference says a single counter is
  used for every scope where the policy is configured with the same
  `counter-key`. The default key adds the API id and the period to keep
  both apart; a `core-token-limit-key` you set still gets the period appended.
- **Only the quota is wired in.** `llm-token-limit` also takes
  `tokens-per-minute`, which answers 429 when the per-minute rate is exceeded,
  and `remaining-tokens-header-name`. The fragment leaves them out; a platform
  team adds them to the `llm-token-limit` element, as a literal or a
  `{{named value}}` because the reference allows no expression for
  `tokens-per-minute`. The simulator supports them; the fragment's tests do not
  cover them.
- **Counters are shared by key.** `rate-limit-by-key` counters with the same
  key are shared across every API that uses that key. The default key includes
  the API ID to keep APIs apart; set `core-rate-limit-key` to share one limit
  across APIs on purpose.
- **Policy XML formats.** These files escape `<`, `>` and `"` inside policy
  expressions (`&lt;JObject&gt;`, `&quot;`), so they are valid XML. The
  [Azure parity lab](../azure-validation/README.md) publishes them as they are.
  The simulator cannot read policies that leave those characters unescaped,
  as the Azure portal allows.
- **Semantic caching can serve a wrong answer.** Microsoft notes it can surface
  responses that are incorrect, outdated or unsafe for the current request, so
  keep the score threshold low, keep `core-semantic-cache-vary-by` identifying
  the caller, and keep `core-content-safety` (with prompt shield) ahead of the
  lookup. Microsoft also recommends a rate-limit policy immediately after any
  cache lookup; the example relies on the global `core-rate-limit`, which runs
  before it.
