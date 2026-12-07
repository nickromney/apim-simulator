# Request scheme cost in versioned routing

Reading the HTTP scheme once per route resolution reduced routing thread CPU time by 24.5% across ten paired batches on the 100-route workload. The end-to-end p95 measurements varied too widely to establish a latency gain.

## Review of the earlier work

The October source profile ranked `_request_scheme` first by self time among application functions for cached versioned routing. Its separate four-condition cache experiment rejected all five timing attempts at preflight. The historical cache speedups and the measurement below use different baselines. [October source profile](../2026-10-06-source-profiles/README.md) · [October timing outcome](../2026-10-06-outcome.md)

On merged main `fdd1d78`, the helper again ranked first by application self time. The outer scan checked 100 routes per request and the inner scan checked 50 routes for the requested version. Both used the same scheme. I scored this change 7.5 (impact 3 × confidence 5 ÷ effort 2).

## Measurements

The in-process gateway received a fresh resource ID on every request and forwarded it to the deterministic HTTPX backend. Both conditions used 100 operations across two versions, the same lockfile and Python 3.13.18 on macOS arm64. Each process warmed up the gateway with 20 requests. Hyperfine 2.0 ran three process warmups and ten measured processes per condition, with 400 measured requests per process.

| Metric | Merged main | Scheme read once |
| --- | ---: | ---: |
| Scheme reads per 400 requests, separate cProfile runs | 60,000 | 400 |
| Candidate protocol checks per 400 requests | 60,000 | 60,000 |
| Median p50, ms | 10.61 | 6.99 |
| Median p95, ms | 42.74 | 30.08 |
| Median p99, ms | 94.09 | 87.74 |
| Median requests/s | 52.0 | 97.2 |
| Median process peak RSS, MiB | 88.91 | 85.38 |
| Mean whole-process wall time, s | 13.80 | 17.61 |

Host load varied. Baseline throughput spanned 19–133 requests/s and candidate throughput spanned 28–240. Whole-process timing includes imports, application setup, warmups and teardown. In the fresh candidate profile, `_match_path_prefix` ranked first by application self time with only 400 calls. That single timing sample gives little basis for a second change.

Two interleaved checks measured CPU more directly. Both discarded three warmup batches and retained all ten measured batches. [Raw samples](samples.json)

- **Individual route resolutions.** Each batch sent 200 distinct IDs through both router versions. Each call got a fresh request. The routers alternated which one saw each ID first to balance shared path-cache hits. Median thread CPU per resolution fell from 0.522 to 0.394 ms. All ten batches improved. The median of their percentage reductions was 24.5%.
- **Whole gateway requests.** Each pair ran 120 measured requests per version in one interpreter. The pair order alternated, each run built a fresh app and cleared the two route-helper caches, and the probe checked the selected version and ID. Median paired process CPU reductions were 29.6% inside route resolution (nine of ten pairs) and 7.2% across the whole request (seven of ten). Candidate p95 improved in four pairs. These timings include the measuring wrappers.

To repeat the individual routing comparison, run these commands from the repository root at the candidate revision. Blocks 0 through 9 report thread CPU milliseconds per resolution. Both routers use the same configuration helpers because this change is confined to `app/proxy.py`.

```sh
evidence_dir=$(mktemp -d)
git show fdd1d78:app/proxy.py > "$evidence_dir/baseline_proxy.py"
PYTHONPATH=. uv run --frozen --extra dev python docs/performance/2026-12-01-routing/compare_router.py "$evidence_dir/baseline_proxy.py"
```

To repeat the standalone timing for either checkout, use a fresh JSONL output path for each condition. Discard its first three rows when computing request metrics. For source attribution, run the inner command once with `--profile routing.pstats` and a separate output path.

```sh
hyperfine --warmup 3 --runs 10 \
  'uv run --frozen --extra dev python scripts/benchmark_varying_gateway.py --scenario versioned-routes --routes 100 --requests 400 --jsonl routing.jsonl'
```

## Behaviour proof

Revision selection still runs first. During synchronous route resolution the headers and URL scheme are fixed. Every candidate uses the original first-hop extraction, whitespace handling, fallback and case folding. Protocol lists stay live on each route. An unrestricted route now incurs one scheme read on a resolution that previously needed none.

Route iteration order, host fallback, version selection, precedence comparisons and declaration-order ties use the same code. The change touches no floating-point calculations or random inputs.

Both the routing and policy generators reproduced their captured baseline bytes, and `sha256sum -c` passed for both files. The 63 routing cases cover header, query and segment versions. The policy fixture covers 50 expressions, eight body cases and two callouts. The focused regression selects different routes on successive HTTP and forwarded-HTTPS requests and counts one scheme read for each.
