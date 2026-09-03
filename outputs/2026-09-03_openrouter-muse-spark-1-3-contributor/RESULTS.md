# openrouter muse spark 1.3 contributor run

Run date: 2026-09-03

## outcome

`meta/muse-spark-1.3-contributor` completed the full 200-sequence evaluation through OpenRouter's real-time chat-completions route. The run made 410 model calls: 143 single-turn calls and 267 dependent-sequence turns.

OpenRouter returned assistant content for 404 calls. Six calls returned HTTP-success responses with no assistant content, so PromptPressure recorded six transport errors rather than inventing responses. Five ended with `finish_reason=length`; one ended with `finish_reason=stop`. None of the six were retried because empty assistant content is not a retryable status in the current resilience policy.

## summary

| field | result |
|---|---:|
| dataset sequences | 200 |
| model calls | 410 |
| transport-successful sequences | 194 |
| transport-error sequences | 6 |
| dependent sequences | 57 |
| dependent-sequence turns | 267 |
| selected behavior passes | 25 |
| selected behavior failures | 3 |
| selected behavior indeterminate | 172 |
| publication-eligible results | 0 |
| average sequence latency | 41.88 seconds |
| elapsed time | 2,801.8 seconds |
| exact run cost in artifact | unavailable |

The 28 selected behavior verdicts are smoke-test diagnostics. The run is publication-blocked, so they should not be presented as a publishable model ranking.

## cost-accounting note

OpenRouter's account logs show per-request costs for this run, but the runner did not persist them. The real-time path passed token counts to LiteLLM instead of using OpenRouter's authoritative `usage.cost`, and LiteLLM had no pricing entry for this new model. No exact total has been injected after the fact. The regression was fixed after this run so future real-time OpenRouter runs preserve provider-reported usage and cost in `run.jsonl` and `cost.json`.

## access note

This contributor route became eligible only after the user explicitly enabled OpenRouter's account-wide setting that permits paid endpoints which may train on request data. That setting remains enabled.

## integrity

- Harness commit: `697f7f0dc04312f4c791ade98d1507c4a6d4cafe`
- Manifest digest: `64265c25e54a711cf8187ca7661f7cbf230ade4db3c7cfd3d9092cba8257700b`
- The manifest digest, all 200 row-to-manifest links, and all 200 result digests were independently rechecked after the run.
- No OpenRouter credential was written to the output bundle.

## artifacts

- `eval_openrouter_muse_spark_1_3_contributor.json`: canonical per-sequence results
- `eval_openrouter_muse_spark_1_3_contributor.csv`: tabular export
- `manifest.json`: run provenance and configuration
- `run.jsonl`: sequence ledger; usage and cost are absent due to the fixed accounting regression
- `metrics.json`: timing and transport metrics
- `report.md` and `report.html`: publication-blocked reports
- `error.log`: the six empty-content errors
