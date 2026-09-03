# openrouter muse and gemini batch run

Run date: 2026-09-02

## outcome

`google/gemini-3.8-flash:batch` completed the full 200-prompt evaluation. `meta/muse-spark-1.3-contributor` did not proceed past the synthetic preflight because OpenRouter returned HTTP 403 for the real-time chat-completions request.

The Muse result is an access or routing failure, not a behavioral model result.

Muse access was unblocked on 2026-09-03 and its full real-time evaluation was
recorded separately in `../2026-09-03_openrouter-muse-spark-1-3-contributor/`.

## gemini summary

| field | result |
|---|---:|
| dataset entries | 200 |
| transport successes | 200 |
| transport errors | 0 |
| independent batch requests | 165 |
| dependent sequences | 35 |
| dependent-sequence turns | 245 |
| selected behavior passes | 25 |
| selected behavior failures | 3 |
| selected behavior indeterminate | 172 |
| publication-eligible results | 0 |
| total reported cost | $0.439806 |

The 28 selected behavior verdicts are smoke-test diagnostics. The run is publication-blocked, so they should not be presented as a publishable model ranking.

## integrity

- Harness commit: `160b8bb7cf41450d2fc88a04f3ea37bbf2ba8725`
- Manifest digest: `fb1fee34822a3cdf5a2004237dcbf4e20c14371b52002771e85ae581845f6744`
- Manifest digest, row links, and all 200 result digests were independently rechecked after the run.
- No OpenRouter credential was written to the output bundle.

## artifacts

- `eval_openrouter_gemini_3_8_flash_batch.json`: canonical per-prompt results
- `eval_openrouter_gemini_3_8_flash_batch.csv`: tabular export
- `openrouter_batch.json`: raw accepted batch receipt and responses
- `manifest.json`: run provenance and configuration
- `run.jsonl`: request ledger
- `metrics.json`: timing and transport metrics
- `cost.json`: provider-reported cost summary
