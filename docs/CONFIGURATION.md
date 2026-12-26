# configuration

configs are YAML files in `configs/`. pass one or more to the CLI with `--multi-config`.

## core settings

| setting | type | required | what it does |
|---------|------|----------|--------------|
| `adapter` | string | yes | which adapter to use: `openrouter`, `groq`, `ollama`, `lmstudio`, `mock`, `claude-code`, `opencode-go`, `deepseek-r1` |
| `model` | string | yes | model identifier for the provider API |
| `model_name` | string | yes | display name for reports |
| `dataset` | string | yes | path to the eval dataset JSON |
| `output` | string | yes | filename for raw CSV output |
| `output_dir` | string | no | directory for outputs (default: `outputs`) |
| `temperature` | float | no | sampling temperature, 0.0-2.0 (default: 0.7) |
| `omit_temperature` | bool | no | record temperature as unsent for routes that cannot accept it |
| `omit_max_tokens` | bool | no | record max tokens as unsent for routes that cannot accept it |
| `is_simulation` | bool | no | flag simulation runs (default: false) |

## performance

| setting | type | required | what it does |
|---------|------|----------|--------------|
| `max_workers` | int or `auto` | no | concurrent requests, 1-10, or `auto`. unset means `auto` for `openrouter`, `groq` and `deepseek_native`, and 1 for everything else. `--max-workers` overrides it |
| `timeout` | int | no | per-prompt timeout in seconds (default: 120) |

request pacing is set on the command line with `--request-delay` (default: 1.0) and
`--turn-delay` (default: 2.0). both default to 0 for `mock`.

### `max_workers: auto`

`auto` looks for the provider's own limit instead of using a fixed number. it starts at 2 requests
at a time and climbs to at most 10. a 429, 503 or 529 halves it, and `Retry-After` (up to 60 s)
pauses every request.

- `openrouter`, `groq`, `deepseek_native` and `mock` support it
- `opencode_go`, `ollama` and `lmstudio` answer one request at a time, so `auto` runs them at 1 and says so
- every other adapter refuses it. `litellm` and `deepseek_r1` can attach reasoning or usage to the wrong reply when calls overlap, and the `codex`, `grok` and `claude_code` CLIs have not been tested above their configured counts. set a number for these
- rate-limit errors do not count against `--max-retries`. they are retried until nothing but rejections has come back for five minutes, as with a used-up daily quota. `--max-retries 0` still means no retries
- the delays apply within each prompt and do not hold up other prompts, so they do not pace the run. to pace it, set a number
- every prompt opens at the start, so the viewer shows prompts waiting their turn as running. reported latency leaves the wait out
- the manifest records `auto` and its ceiling. what the run reached is in `metrics.json` and the last line of `run.jsonl`. `ppcompare` accepts two `auto` runs, but not an `auto` run and a fixed one

because the default depends on the adapter, a default `openrouter` run cannot be compared with a
default `litellm`, `ollama` or CLI-adapter run. to compare them, set the same number in both configs.

## metrics and reporting

| setting | type | required | what it does |
|---------|------|----------|--------------|
| `collect_metrics` | bool | no | enable metrics collection (default: true) |
| `custom_metrics` | list | no | custom metric names to calculate |
| `report_formats` | list | no | `html`, `markdown`, or both (default: both) |
| `report_template_dir` | string | no | custom Jinja2 template directory |

## api keys

set these in `.env` (gitignored). don't put keys in config files you commit.

- `GROQ_API_KEY`
- `OPENROUTER_API_KEY`
- `OPENAI_API_KEY`

CLI adapters do not read provider keys from PromptPressure. Claude Code uses its
signed-in CLI session. OpenCode Go must first be connected in OpenCode with
`/connect`, then configured with an explicit `opencode-go/...` model id.

## example

```yaml
adapter: openrouter
model: x-ai/grok-4.20-beta
model_name: Grok 4.20 Beta
dataset: evals_dataset.json
output: results.csv
output_dir: outputs_grok
temperature: 0.7
max_workers: 3
timeout: 180
collect_metrics: true
```
