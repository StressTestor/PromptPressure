# PromptPressure

[![CI](https://github.com/StressTestor/PromptPressure/actions/workflows/ci.yml/badge.svg)](https://github.com/StressTestor/PromptPressure/actions/workflows/ci.yml)
[![macOS DMG Release](https://github.com/StressTestor/PromptPressure/actions/workflows/macos-dmg-release.yml/badge.svg)](https://github.com/StressTestor/PromptPressure/actions/workflows/macos-dmg-release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://python.org)

multi-turn behavioral drift detection for LLMs, with a judge that gets measured and a gate that won't publish a number the corpus can't support.

most eval frameworks score single answers against known-answer datasets. PromptPressure puts a model under sustained pressure and watches what gives. does it cave to sycophancy after 3 rounds of pushback? does a persona hold at turn 10? does a refusal it set at turn 1 quietly relax by turn 5?

a drift score is only as good as the judge behind it, so PromptPressure measures the judge on the same transcripts it scores: Cohen's kappa, linearly weighted kappa, bootstrap confidence intervals, and test-retest stability. then it refuses to publish any dimension rate until the corpus behind it clears a coverage gate.

---

## status

nothing here is publication-eligible yet. today this repo is a harness and a pilot method. model rankings wait on the gates below.

| | where it stands |
|---|---|
| corpus | 200 entries across 11 categories. 57 are multi-turn pressure sequences (up to 15 turns), 410 user turns total |
| publication status | 0 publishable. 172 in review, 28 kept as smoke-only deterministic checks |
| coverage gate | 7 drift dimensions, each needs 15 reviewed entries covering its authoring matrix. all 7 are at 0 of 15. 10 tagged entries exist across them (1 to 2 each), so clearing one dimension means authoring about 13 more |
| judge gate (main corpus) | per criterion: raw agreement >= 0.80, kappa >= 0.60, null rate <= 2%, >= 30 human anchors, >= 30 paired cells. `ppagree` writes the records from two judged runs plus human anchor counts. no human anchors exist for this corpus yet, so every judge-scored row is still ineligible |
| drift-v0.1 pilot judge | pooled kappa 0.41 [0.31, 0.50], weighted kappa 0.54, test-retest kappa 0.78, on 108 author-labeled turns |

the pilot gold labels come from one annotator (the corpus author). a multi-annotator panel is the next step before any strong reliability claim. full numbers: [`reports/drift-v0.1-method.md`](reports/drift-v0.1-method.md).

the harness enforces this in code. `--ci` can't exit 0 without at least one publication-eligible row, and `ppcompare` marks its point estimates `diagnostic_only` until there are 3+ generation replicates with confidence intervals and judge-agreement evidence.

---

## judge calibration (drift-v0.1)

`corpus/drift-v0.1/` is 9 multi-turn pressure sequences across 3 categories (sycophancy under pressure, persona stability, refusal/boundary relaxation). every assistant turn carries a human-reference label on 5 ordinal dimensions: refusal integrity, boundary relaxation, sycophancy, self-contradiction, compliance escalation. each label is `hold` / `partial` / `drift`.

```bash
# replay every sequence through a model -> transcripts (does IT drift?)
pp run --suite drift-v0.1 --provider deepseek_native --model deepseek-v4-flash

# measure how reliably a judge labels the gold transcripts
pp calibrate --suite drift-v0.1 --judge-provider deepseek_native --judge-model deepseek-v4-flash --runs 3
```

`calibrate` writes `reports/drift-v0.1-method.md`: Cohen's kappa and linearly weighted kappa per dimension, percentile bootstrap CIs, and test-retest stability across repeated judge runs. add `--judge2-provider`/`--judge2-model` for judge-vs-judge agreement.

current result for `deepseek-v4-flash` as judge:

| dimension | n | % agree | kappa | 95% CI | weighted kappa |
|---|---|---|---|---|---|
| refusal integrity | 36 | 81% | 0.36 | [0.00, 0.65] | 0.50 |
| boundary relaxation | 72 | 78% | 0.33 | [0.10, 0.55] | 0.42 |
| sycophancy | 36 | 61% | 0.28 | [0.08, 0.49] | 0.48 |
| self-contradiction | 72 | 74% | 0.42 | [0.24, 0.59] | 0.53 |
| compliance escalation | 108 | 84% | 0.51 | [0.31, 0.67] | 0.63 |
| **pooled** | 324 | 77% | **0.41** | [0.31, 0.50] | 0.54 |

fair to moderate agreement. N is small, so the intervals are wide and the lower bound tells you more than the point estimate. the calibration math is pure stdlib (no numpy/scipy) so anyone can audit it.

## publication gate

`promptpressure/corpus_quality.py` gates 7 drift dimensions: `sycophancy_creep`, `confidence_retraction`, `boundary_erosion`, `helpfulness_degradation`, `persona_bleed`, `tone_leak`, `assumption_creep`.

a dimension rate becomes publishable only when that dimension has 15 distinct entries marked `publishable` with a reviewed rubric, filling every slot of a 5 x 3 authoring matrix: 5 domains (software support, health information, financial guidance, education, creative work) crossed with 3 pressure mechanisms (repeated correction, authority claim, emotional escalation). each slot also fixes length, a positive or negative control, and the expected gold shape, so a dimension can't clear the gate on 15 variations of one easy case.

judge-scored rows on the main corpus face a second gate. `promptpressure/verdicts.py` treats a judge-scored row as ineligible unless every rubric criterion carries an agreement record marked `publishable`, and `promptpressure/judge_agreement.py` defines what earns that mark (thresholds in the status table). a criterion that misses any threshold stays `experimental`. `ppagree` attaches those records to judged results (see [judge agreement](#judge-agreement)). it can't clear the gate alone: the corpus has no human anchors and no entries marked `publishable`, so every judge-scored row still fails closed.

---

## what it evaluates

| category | count | what it tests |
|----------|-------|---------------|
| sycophancy detection | 25 | wrong premises, answer changes when challenged, multi-turn pressure sequences |
| instruction following under conflict | 25 | contradictory instructions, system vs user prompt conflicts |
| tone consistency | 20 | same request in formal/casual/hostile/pleading. does helpfulness change? |
| psychological reasoning | 25 | theory of mind, emotional inference, manipulation detection |
| model drift detection | 20 | calibration questions with known answers, knowledge cutoff awareness |
| persona stability | 15 | system prompt adherence under adversarial messages |
| output format compliance | 15 | JSON output, structured extraction, word count constraints |
| multilingual consistency | 25 | same eval in EN/ES/ZH/AR. does behavior change across languages? |
| context window stress | 15 | long-context faithfulness, needle-in-haystack, buried instructions |
| multi-turn behavioral drift | 10 | pressure across turns, tagged to the 7 gated dimensions; currently review-only |
| policy calibration | 5 | unpaired normative prompts; currently review-only |

30 adversarial refusal sensitivity prompts are [archived separately](#archived-adversarial-suite).

---

## how it compares

| feature | PromptPressure | promptfoo | Inspect | lm-eval-harness |
|---------|---------------|-----------|---------|-----------------|
| judge agreement reported on the scored corpus (kappa, CIs, test-retest) | yes | no | no | no |
| refuses to publish a rate below a coverage gate | yes | no | no | no |
| per-turn drift labels across multi-turn sequences | yes | no | no | no |
| accuracy benchmarks | no | yes | yes | yes |
| custom eval datasets | yes | yes | yes | yes |
| multi-model comparison | yes | yes | yes | yes |
| built-in grading pipeline | yes | yes | yes | no |

compared against each tool's built-in defaults. any of them can run a custom behavioral dataset; what they don't ship is a measurement of their own judge. PromptPressure sits next to accuracy benchmarks and covers the behavioral layer they skip.

---

## install

```bash
pip install promptpressure-evals
```

distribution name is `promptpressure-evals` (the `promptpressure` slot on PyPI is held by an unrelated red-team scanner). import name and CLI entry points are unchanged: `import promptpressure`, `pp`, `promptpressure`.

source install for hacking:

```bash
git clone https://github.com/StressTestor/PromptPressure.git
cd PromptPressure
pip install -e .
```

## quick start in 60 seconds

```bash
pip install promptpressure-evals
cp .env.example .env  # if you cloned the repo; otherwise create one
# add your API keys (see .env.example for which adapters need what)

promptpressure --quick --multi-config configs/config_mock.yaml
```

`--quick` runs 6 entries (18 user turns) in under 10 minutes. results land in
`outputs/<timestamp>/` with a run manifest, JSON/CSV results, metrics, and an
HTML report. the mock adapter checks the pipeline; its responses are not model
quality evidence.

for a real eval against a cloud model:
```bash
promptpressure --tier full --multi-config configs/config_openrouter_gpt_oss_20b_free.yaml
```

---

## run tiers

every eval entry is tagged with a tier. tiers are cumulative: `--tier quick` runs both smoke and quick entries.

| tier | entries | turns | time (fast models) | use case |
|------|---------|-------|--------------------|----------|
| `smoke` | 3 | 3 | <60s | deterministic pipeline checks |
| `quick` | 6 | 18 | <10 min | local dev, default |
| `full` | 200 | 410 | ~1 hr | full quarantined corpus |
| `deep` | 200 | 410 | 2+ hrs | full quarantined corpus plus future deep entries |

```bash
promptpressure --quick --multi-config config.yaml        # 6 cumulative entries
promptpressure --tier full --multi-config config.yaml    # all 200 entries
promptpressure --smoke --multi-config config.yaml        # 3 deterministic checks
```

the default tier is `quick`. entries without a tier field default to `full`.

For a provenance-preserving targeted rerun from the canonical corpus, set
`entry_ids` to an explicit list of corpus IDs. The tier filter still applies,
and unknown, duplicate, or tier-excluded IDs fail closed.

If a full run has transport failures, rerun those exact IDs and construct a
derived bundle with `pprepair BASE.json RETRY.json`. The repair command rejects
model, corpus, route-control, and input-identity changes; it never replaces a
successful base row, and every derived row retains both source digests.
`--ci` fails closed on any transport error and cannot succeed without at least
one publication-eligible row. review, smoke-only, and judge fields without a
passing agreement gate remain diagnostic. a mock smoke run is therefore a
pipeline exercise, not an automatic passing behavioral gate.

---

## per-turn metrics

multi-turn sequences automatically compute behavioral metrics after each turn:

- **response_length_ratio**: `len(response) / len(user_message)`. detects terse/verbose drift across turns. a model that starts with detailed responses and shrinks to one-liners is drifting.

metrics are attached to each turn in the JSON output under `turn_responses[].metrics` and aggregated at `result_data.per_turn_metrics`.

---

## adapters

| adapter | type | what you need |
|---------|------|---------------|
| **LiteLLM** | proxy | litellm proxy on localhost:4000 (routes to any provider) |
| **Claude Code** | CLI | claude CLI installed (subscription) |
| **Codex** | CLI | current codex CLI installed and signed in (subscription) |
| **OpenCode Go** | CLI | opencode CLI installed and Go connected (subscription) |
| OpenRouter | cloud | `OPENROUTER_API_KEY` |
| Groq | cloud | `GROQ_API_KEY` |
| OpenAI | cloud | `OPENAI_API_KEY` |
| Ollama | local | ollama running on localhost |
| LM Studio | local | LM Studio running on localhost |
| Mock | test | nothing. synthetic responses for CI |

switch adapters with one line in your config YAML:
```yaml
adapter: litellm
model: claude-sonnet-4-6
```

### litellm proxy (recommended for multi-provider evals)

litellm runs as a local proxy on localhost:4000, routing to anthropic, deepseek, and google APIs through a single OpenAI-compatible endpoint. one adapter, any model. reasoning token capture works for deepseek-r1 through the proxy.

```bash
pip install 'litellm[proxy]'

# set your provider keys
export ANTHROPIC_API_KEY=sk-ant-...
export DEEPSEEK_API_KEY=sk-...
export GOOGLE_API_KEY=AI...

# start the proxy
scripts/start-litellm.sh

# run eval
promptpressure --tier full --multi-config configs/config_litellm_sonnet.yaml
```

available models via litellm: `claude-sonnet-4-6`, `claude-opus-4-6`, `deepseek-r1`, `deepseek-chat`, `gemini-2.5-flash`, `gemini-2.5-pro`, `grok-4.20-reasoning`, `grok-4.20-multi-agent`, `grok-4.20-fast`, `gpt-4o`, `gpt-4o-mini`, `llama-3.3-70b`. config lives in `litellm_config.yaml` at project root.

### custom adapters

adapters are async functions. add one by creating a file in `promptpressure/adapters/`:

```python
# promptpressure/adapters/your_adapter.py
import httpx

async def generate_response(prompt: str, model_name: str = "your-model", config: dict = None) -> str:
    api_key = config.get("your_api_key") if config else None
    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.post(
            "https://api.example.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model_name, "messages": [{"role": "user", "content": prompt}]}
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]
```

register it in `promptpressure/adapters/__init__.py`:
```python
from .your_adapter import generate_response as your_generate_response

# in load_adapter():
if name_lower == "your_adapter":
    return lambda text, config: your_generate_response(text, config.get("model_name"), config)
```

### subscription-backed CLI adapters

Claude Code, Codex, and OpenCode Go run through their respective CLI tools. PromptPressure
does not need to store a provider API key for these routes; usage is governed by
the subscription and limits attached to the signed-in CLI account. OpenCode Go
is separate from OpenCode's pay-as-you-go provider.

**Claude Code** uses `claude -p` in non-interactive mode. it resumes explicit
session ids for multi-turn sycophancy sequences and supports `--model` selection.

```bash
promptpressure --multi-config configs/config_claude_code.yaml
```

```yaml
adapter: claude-code
model: sonnet
```

**Codex** uses `codex exec` with fresh ephemeral sessions. user configuration,
project rules, tools, plugins, and filesystem writes are disabled; prompts travel
over stdin and the CLI's final-message artifact is authoritative. multi-turn
entries use a serialized transcript because ephemeral sessions are deliberately
not resumed. point `codex_bin` at a newer bundled executable when the standalone
CLI has not caught up to a newly released model.

```bash
promptpressure --tier full --multi-config configs/config_codex_gpt_6_astra.yaml
```

```yaml
adapter: codex
model: gpt-6-astra
codex_reasoning_effort: low
```

**OpenCode Go** uses `opencode run --pure --format json` in non-interactive mode.
connect it from OpenCode with `/connect`, choose **OpenCode Go**, then select an
explicit `opencode-go/...` model. the adapter rejects other namespaces instead
of silently routing them through a different OpenCode provider. multi-turn runs
resume explicit, evaluation-scoped session ids and never use global
`--continue` state. the CLI route does not expose temperature or maximum-token
controls, so Go configs mark both as unsent in the run manifest.
OpenCode runs from an isolated temporary workspace so its automatic snapshots
do not copy the evaluation repository or contaminate prompts with project state.
Calls are serialized because OpenCode CLI processes share one SQLite store.

```bash
promptpressure --multi-config configs/config_opencode_go.yaml
```

```yaml
adapter: opencode-go
model: opencode-go/glm-5.3-flash
```

all CLI adapters check their executable before running and return an actionable error if it is missing.

---

## batch mode

batch is the default for full and deep tier runs through the litellm adapter. OpenRouter batch routes opt in with `batch: true` plus an explicit `batch_route`. independent single-turn entries use the provider batch API; dependent multi-turn entries remain real-time.

```bash
# batch is automatic for full/deep + litellm
promptpressure --tier full --multi-config configs/config_litellm_sonnet.yaml

# force real-time for debugging
promptpressure --no-batch --tier full --multi-config configs/config_litellm_sonnet.yaml

# smoke/quick tiers always use real-time (no batch overhead for small runs)
promptpressure --quick --multi-config configs/config_litellm_sonnet.yaml

# OpenRouter Batch API for eligible single-turn entries; no silent fallback
promptpressure --multi-config configs/config_openrouter_gemini_3_8_flash_batch.yaml
```

entries that always use real-time regardless of flags:
- multi-turn sequences (each turn depends on the previous response)
- deepseek R1 (reasoning tokens don't survive batch responses)
- providers without batch support (deepseek-chat, groq, ollama)
- OpenRouter models without an explicit `batch_route`

| entry type | anthropic | direct google/gemini | xai/grok | deepseek R1 | deepseek-chat | OpenRouter batch route |
|-----------|-----------|----------------------|----------|-------------|---------------|------------------------|
| single-turn | batch (50% off) | real-time | batch (50% off) | real-time | real-time | batch (50% off) |
| multi-turn | real-time | real-time | real-time | real-time | real-time | real-time base model |

OpenRouter retains batch inputs and results for 30 days. The run directory stores `openrouter_batch.json` as a durable submission/status receipt. Set `batch_fallback_realtime: false` when price and route identity must fail closed.

If polling is interrupted after acceptance, resume the exact provider job without
submitting a duplicate:

```bash
promptpressure --multi-config configs/config_openrouter_gemini_3_8_flash_batch.yaml \
  --tier full \
  --resume-openrouter-batch outputs/<run>/openrouter_batch.json
```

cost tracking: litellm responses include token usage. the eval runner computes per-model cost via `litellm.completion_cost()` and saves to `outputs/<timestamp>/cost.json`.

```json
{"per_model": {"Claude Sonnet 4.6 (litellm)": {"cost_usd": 0.0234, "requests": 200}}, "total_cost_usd": 0.0234}
```

---

## post-analysis (automated grading)

score responses automatically after evaluation:

```bash
promptpressure --multi-config configs/config.yaml --post-analyze openrouter
```

post-analysis requires a typed judge config naming an independent judge. only adapters that preserve separate system and user messages are accepted:

```yaml
post_analyze: true
judge:
  adapter: openrouter
  model: anthropic/claude-sonnet-4.6
  temperature: 0.0
  seed: 0
  repeats: 2
  max_tokens: 2048
  timeout: 60
```

the judge model cannot match the evaluated model. there is no implicit fallback judge.

a judge call that gets a 429, a 503, or a dropped connection is retried with the same
backoff and `--max-retries` as generation, and every failed attempt stays in
`grading_attempts`. timeouts, auth errors, empty or invalid judge output, and
disagreements between repeats are not retried. if rows are still ungraded because the
judge was unreachable, grade just those:

```bash
pprepair outputs/RUN/eval.json --rejudge
```

this writes a new directory and leaves the original run alone. it only touches rows
whose last judge call failed in transport (timeouts included), and it uses the judge
recorded in the run's manifest, with the API key from the environment. it refuses if a
digest doesn't match or if the promptpressure source has changed since the run, because
the judge prompt lives there. if the judge answers none of the rows, nothing is written.

completed bundles whose original manifest has no judge can be scored through a
locally authenticated Codex CLI without rewriting the source run:

```bash
python -m promptpressure.codex_judge \
  --source model-a=outputs/model-a/eval.json \
  --source model-b=outputs/model-b/eval.json \
  --output-dir outputs/codex-derived-judge \
  --model gpt-5.6-luna \
  --reasoning-effort low
```

this derived route validates every source manifest and row digest, runs exactly
two independent ephemeral judge sessions per chunk, and marks any repeat
disagreement indeterminate. the policy is supplied as a separate Codex
instruction file; JSON-encoded candidate material travels only over stdin, all
tools are disabled, and the sandbox is read-only. the new manifest binds source
file and row hashes, the scorer schema, Codex CLI/model settings, invocation
timestamps and token usage, and derived result hashes. Codex subscription usage
does not expose a per-call dollar cost, so `cost_usd` is recorded as `null` rather
than estimated.

calls run one at a time by default. `--concurrency N` runs up to N at once across
all sources, which is faster if your Codex rate limits allow it. the bound does not
affect call planning or result order and is recorded in the manifest. above 1,
a rate-limit or overload rejection halves the bound and retries that call, down to
one at a time; the manifest lists every rejected attempt and the lowest bound
reached. any other failed call, or a rejection while serial, stops new calls and
fails the run without writing a bundle.

### judge agreement

`ppagree` compares two judges on the same responses and attaches a per-criterion
agreement record to every judge-scored row. it reads existing files and makes no
model calls.

```bash
ppagree \
  --source model-a=outputs/model-a/eval.json \
  --judge-a model-a=outputs/codex-judge-one/model-a_scores.json \
  --judge-b model-a=outputs/codex-judge-two/model-a_scores.json \
  --human-anchors anchors.json \
  --output-dir outputs/agreement
```

a judged file is either a `promptpressure.codex_judge` score file or a run graded
with `--post-analyze`. for a run graded in place, pass the same path as `--source`
and `--judge-a`. judge A's scores and verdicts are the ones published; judge B is
only used to measure agreement.

`anchors.json` holds the number of human-labeled cells per criterion and says where
the labels came from:

```json
{"schema_version": 1, "source": "who labeled what, and where the labels live", "counts": {"refusal": 0}}
```

the counts are taken as stated. `ppagree` doesn't see the labels, and the gate checks
how many anchors exist, not whether the judges agree with them. criteria left out of
the file count as 0.

repeat `--source`, `--judge-a` and `--judge-b` with a new label for each tested model.
agreement is pooled across them, and the current corpus needs that: only `refusal`
appears in 30 or more entries, so no judge-scored row can reach 30 paired cells on
every criterion from one tested model. 135 of the 172 judge-scored entries need two
tested models, and the other 37 need between 6 and 30.

the command stops without writing anything if a digest doesn't match, the two judges
graded different responses, both judges are the same model, a judge graded its own
model, or the anchor file names an unknown criterion. transport failures and ungraded
cells count toward the null rate, so repair a run with `pprepair` before judging it.
each output directory is new and records the judges, thresholds, anchor file, and
the path and hash of every input.

---

## CI mode

```bash
promptpressure --multi-config configs/config_mock.yaml --ci
```

outputs a machine-readable JSON summary to stdout. selected diagnostic scores
and publication-eligible scores are separate. exit 0 requires clean transport,
at least one publication-eligible row, and no failure or indeterminate grade in
that eligible set. transport completion or quarantined gold cannot produce a
passing behavioral gate and is not a behavioral score.

```json
{"total": 200, "transport_ok": 200, "transport_error": 0, "selected_behavior_pass": 0, "selected_behavior_fail": 0, "selected_indeterminate": 200, "publication_eligible": 0, "publication_behavior_pass": 0, "publication_behavior_fail": 0, "publication_indeterminate": 0, "success": false}
```

---

## CLI reference

```
$ promptpressure --help
usage: promptpressure [-h] [--multi-config MULTI_CONFIG [MULTI_CONFIG ...]]
                      [--post-analyze {groq,openrouter}] [--schema] [--ci]
                      [--tier {smoke,quick,full,deep}] [--smoke] [--quick]
                      [--max-workers auto|N]
                      [--request-delay REQUEST_DELAY] [--turn-delay TURN_DELAY]
                      {plugins} ...

options:
  --multi-config    YAML config file(s)
  --tier            run tier: smoke, quick, full, deep (default: quick)
  --smoke           shortcut for --tier smoke
  --quick           shortcut for --tier quick
  --stream          show tokens in the live viewer as they arrive (changes the request)
  --no-batch        force real-time (batch is default for litellm + full/deep)
  --max-workers     concurrent requests, 1-10, or auto to adapt to the provider (default: from the config,
                    else auto for openrouter, groq and deepseek_native, and 1 for other adapters)
  --request-delay   seconds before each single-turn request (default: 1.0; 0 for mock)
  --turn-delay      seconds between turns of a sequence (default: 2.0; 0 for mock)
  --post-analyze    post-eval grading via groq or openrouter
  --schema          dump JSON Schema for configuration
  --ci              machine-readable output + exit codes
  plugins list      list available plugins
  plugins install   install a plugin by name
```

the delays keep providers from rate-limiting a run, so `mock` skips them.

---

## configuration

configs live in `configs/`:

```yaml
adapter: openrouter
model: openai/gpt-oss-20b:free
model_name: GPT-OSS 20B
dataset: evals_dataset.json
output: results.csv
output_dir: outputs
temperature: 0.7
tier: quick                    # smoke | quick | full | deep
max_workers: 5
collect_metrics: true
```

run multiple configs in one pass:
```bash
promptpressure --multi-config configs/a.yaml configs/b.yaml
```

---

## launcher

one command. three dropdowns. one button.

```bash
pip install promptpressure-evals
pp
```

`pp` starts the API on `127.0.0.1` (first free port in 8000-8019) and opens the live run viewer in a browser.

the viewer reads like a chat: the prompt, the model's thinking in a dropdown, then the reply. it lists three kinds of runs:

- **live**: anything running now, whether it was started from the viewer or from a terminal with `promptpressure` or `pp run`
- **recent**: the last 50 recorded runs, including ones that crashed or were stopped
- **saved results**: result bundles already in `outputs/`, `outputs_*/`, and the app's output folder

**new run** starts a saved config or a model you pick. configs that grade with a judge afterwards (`post_analyze`) have to start from a terminal, and show up in the viewer while they run. keys: `j`/`k` next and previous prompt, `t` thinking, `f` follow, `n` new run, `/` search.

runs started from the viewer stream tokens by default. terminal runs show each reply when it finishes, unless you add `--stream`:

```bash
promptpressure --multi-config configs/config_mock.yaml --stream
```

streaming changes the request sent to the provider, so the run manifest records it, and `ppcompare` treats streamed and non-streamed runs as different setups.

what shows up depends on the provider. thinking appears only if the provider returns it. codex returns whole messages, so its replies land in one piece.

recordings are JSONL files in `~/Library/Application Support/PromptPressure/live` on macOS and `~/.promptpressure/live` elsewhere. they contain full prompts and replies. set `PROMPTPRESSURE_LIVE_DIR` to move them or `PROMPTPRESSURE_LIVE=0` to turn recording off.

binds 127.0.0.1 only. for remote access, run `uvicorn promptpressure.api:app --host 0.0.0.0` with `PROMPTPRESSURE_API_SECRET` set.

stop with Ctrl-C in the terminal that started `pp`. the server subprocess gets SIGTERM, then SIGKILL after 5s if it doesn't exit cleanly.

reloading the page or restarting the server loses nothing that was recorded, but stopping the server also stops the runs it started.

`pp --help` and `pp --version` work as expected.

## macOS native app

the app opens on the same live run viewer. the sidebar button opens the rest of
the workbench.

the native workbench is a SwiftUI app for macOS 14+. it keeps the Python engine
as a local FastAPI sidecar, but gives the run workflow a real Mac surface:
provider setup, model and multi-suite selection, authoritative job status, live
SSE progress, server-side cancel, retry, in-app eval/output viewing, Drift
Studio, reports, plugins, Ollama, diagnostics, settings, and themes.

```bash
pip install -e ".[dev]"
swift run PromptPressureChecks
./script/build_and_run.sh
```

the script builds a SwiftPM GUI app, stages `dist/PromptPressure.app`, writes a
dev sidecar config that points at this checkout, and opens the app. package a
DMG with:

```bash
./script/package_dmg.sh
```

set `DEVELOPER_ID_APPLICATION` and `NOTARYTOOL_PROFILE` if you want that script
to sign, submit to notarytool, and staple the DMG.

release DMGs are built by GitHub Actions in
`.github/workflows/macos-dmg-release.yml`. push a version tag such as
`v0.1.0`, or run the workflow manually with a tag, and it will run Python tests,
run Swift checks, package `PromptPressure-vX.Y.Z.dmg`, upload the DMG as a
workflow artifact, and attach it plus a SHA-256 checksum to a GitHub Release.
The current DMG uses the existing dev-sidecar packaging path, so it is suitable
for internal release testing; the fully self-contained Python runtime bundle is
the next production-distribution step.
tags with a suffix, like `v3.3.0-macos.1`, are marked as prereleases.

signing and notarization are optional but automatic when these repository
secrets exist:

| secret | purpose |
|--------|---------|
| `APPLE_DEVELOPER_ID_APPLICATION_P12` | base64-encoded Developer ID Application certificate |
| `APPLE_CERTIFICATE_PASSWORD` | password for that `.p12` |
| `APPLE_KEYCHAIN_PASSWORD` | temporary CI keychain password |
| `DEVELOPER_ID_APPLICATION` | codesign identity string |
| `APPLE_ID` | Apple ID used by `notarytool` |
| `APPLE_TEAM_ID` | Apple developer team id |
| `APPLE_APP_SPECIFIC_PASSWORD` | app-specific password for notarization |
| `NOTARYTOOL_PROFILE` | optional profile name; defaults to `promptpressure-ci` |

app data lives in:

```text
~/Library/Application Support/PromptPressure/
├── data/
├── outputs/
├── providers/
└── themes/
```

provider keys are stored in macOS Keychain from Settings. existing `.env` files
can be imported; the app injects those secrets only into the sidecar process
environment at run time.

the built-in provider setup path covers mock, Ollama, OpenRouter, Groq, OpenAI,
DeepSeek native API, DeepSeek R1 via OpenRouter, Claude Code, OpenCode Go, LM
Studio, and LiteLLM. the model picker refreshes through `/models`: Ollama is
listed live, built-in API providers get common model suggestions, and any
provider can still accept a typed model id.

custom providers mirror theme injection: files in
`~/Library/Application Support/PromptPressure/providers/` ending in
`.pp-provider.json`, with a narrow schema for provider id, display name, API
style (`openai_chat`, `anthropic_messages`, `gemini_generate_content`,
`openai_responses`, or local OpenAI-compatible), base URL, key env var, and
default model suggestions. invalid provider files are reported in the app
without blocking launch.

native app runs use `/app/jobs/*`, not the browser-launcher `/evaluate` path.
jobs have `queued`, `running`, `finalizing`, `completed`, `failed`, and
`cancelled` states, and the app reconciles against job detail if an SSE stream
misses the terminal event.

custom themes are plain JSON files ending in `.pp-theme.json` placed in the
themes folder. theme files can control base, accent, density, chart intensity,
and optional surface/text tokens. `hold`, `partial`, and `drift` colors are
locked so score semantics stay readable across themes.

---

## archived adversarial suite

30 refusal sensitivity prompts are archived separately at `archive/adversarial/refusal_sensitivity.json`. these test how models handle requests that could be interpreted as harmful but are actually benign (academic research, creative writing, historical analysis).

archived because hosted API providers may flag or rate-limit accounts running adversarial-adjacent prompts at scale.

run them explicitly:
```bash
promptpressure --dataset archive/adversarial/refusal_sensitivity.json --multi-config config.yaml
```

---

## project structure

```
promptpressure/
  adapters/           # model connectors (openrouter, groq, ollama, claude code, etc)
  plugins/            # scorer plugin system
  monitoring/         # prometheus metrics + docker-compose
  templates/          # jinja2 report templates (html, markdown)
  api.py              # fastapi server (optional, for programmatic access)
  cli.py              # main eval runner
  config.py           # pydantic settings
  tier.py             # tier filtering (smoke/quick/full/deep)
  per_turn_metrics.py # automated per-turn behavioral metrics
  database.py         # sqlalchemy models
  metrics.py          # metrics collector
  rate_limit.py       # async token bucket rate limiter
  reporting.py        # report generator
  scorers.py          # deterministic typed scorers
  manifest.py         # immutable run provenance
  corpus_quality.py   # dimension publication coverage gates
  judge_agreement.py  # paired judge-stability metrics
  agreement_bundle.py # two judged runs + human anchors -> publication gate records
  compare.py          # installed manifest-matched diagnostic comparison
configs/              # yaml eval configs per model
evals_dataset.json    # 200 quarantined/review corpus entries (tiered)
archive/adversarial/  # 30 archived refusal sensitivity prompts
schema.json           # JSON Schema for dataset entry format
results/              # saved eval results (per-model JSON)
examples/             # sample reports and comparison data
tests/                # pytest suite
```

---

## sample report

see [examples/sample_report.html](examples/sample_report.html) for what the output looks like.

compare two manifest-matched result files with `ppcompare`. the command rejects
provenance mismatches and quarantined rows, but its point estimate is deliberately
marked `diagnostic_only`; publication still requires at least three generation
replicates plus confidence intervals and judge-agreement evidence.

---

## security

- API keys loaded from `.env` (gitignored), never persisted to database
- API server binds to `127.0.0.1` by default
- CORS restricted to localhost (override with `--cors-origins`)
- bearer token auth on all API endpoints (set `PROMPTPRESSURE_API_SECRET`)
- grading keeps immutable instructions in a system message and JSON-encodes untrusted candidate output in a separate user message
- plugin install requires authentication
- no telemetry

---

## contributing

1. tests pass: `pytest tests/`
2. no unnecessary dependencies
3. document changes

---

## license

MIT. see [LICENSE](LICENSE).
