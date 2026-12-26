# v1.7 AsyncIO Refactor + Database Integration

import os
import argparse
import json
import csv
import traceback
import time
import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

from tqdm import tqdm

from promptpressure.adapters import load_adapter
from promptpressure.metrics import MetricsCollector, get_metrics_analyzer
from promptpressure.monitoring import start_metrics_server, stop_metrics_server, record_api_request, record_evaluation_start, record_evaluation_end, record_prompt_processing, record_response, update_custom_metrics
from promptpressure.reporting import ReportGenerator
from promptpressure.database import init_db, get_db_session, Evaluation, Result, Metric, DATABASE_URL
from promptpressure.per_turn_metrics import compute_turn_metrics
from promptpressure.tier import filter_by_tier
from promptpressure.batch import (
    BatchAcceptedError,
    CostTracker,
    should_use_realtime,
    run_batch,
)
from promptpressure.manifest import (
    SCORER_SCHEMA_VERSION,
    build_manifest,
    canonical_sha256,
    manifest_digest,
    result_digest,
    resolved_manifest_config,
    stamp_manifest_digest,
)
from promptpressure.live import LiveRun
from promptpressure.rate_limit import AdaptiveLimit, default_workers, resolve_auto_workers
from promptpressure.run_log import RunLog
from promptpressure.resilience import (
    EmptyAssistantContentError,
    classify_error,
    describe_error,
    increase_completion_allowance,
    is_retryable,
    retry_with_backoff,
)
from promptpressure.grading import (
    apply_deterministic_scoring,
    post_analyze_groq,
    post_analyze_openrouter,
)
from promptpressure.scorers import validate_scoring_spec
from promptpressure.verdicts import summarize_publication_results, summarize_results


def result_semantics(entry, transport_ok):
    """Return explicit result states without inferring behavior from transport."""
    return {
        "success": transport_ok,  # deprecated compatibility field; transport only
        "transport_status": "ok" if transport_ok else "error",
        "grading_status": "not_run",
        "behavioral_verdict": None,
        "expected_behavior": entry.get("expected_behavior"),
        "per_turn_expectations": entry.get("per_turn_expectations", []),
        "scoring": entry.get("scoring"),
        "metadata": entry.get("metadata", {}),
        "publication_status": entry.get("publication_status", "review"),
        "category": entry.get("category"),
        "subcategory": entry.get("subcategory"),
    }


def _attempt_record(*, attempt, max_tokens, diagnostics=None, error=None):
    """Return a JSON-safe record for one provider attempt."""
    details = diagnostics if isinstance(diagnostics, dict) else {}
    record = {
        "attempt": attempt,
        "status": "error" if error is not None else "ok",
        "max_tokens": max_tokens,
        "usage": details.get("usage") or {},
    }
    if error is not None:
        record["error"] = describe_error(error)
        record["error_type"] = classify_error(error)
        finish_reason = getattr(error, "finish_reason", None)
        if finish_reason is not None:
            record["finish_reason"] = finish_reason
    return record


def _aggregate_attempt_usage(attempts):
    """Sum numeric usage fields across provider attempts."""
    totals = {}
    for attempt in attempts:
        usage = attempt.get("usage") if isinstance(attempt, dict) else None
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[key] = totals.get(key, 0) + value
    return totals


def _runtime_provider_parameters(config, adapter, dynamic_parameters=None):
    """Return non-secret provider knobs that materially affect generation."""
    parameters = {}
    if adapter == "codex":
        parameters["reasoning_effort"] = str(
            config.get("codex_reasoning_effort")
            or config.get("reasoning_effort")
            or "low"
        )
    if dynamic_parameters:
        parameters.update(dynamic_parameters)
    return parameters


def build_ci_summary(results):
    selected = summarize_results(results)
    publishable = summarize_publication_results(results)
    summary = {
        "total": selected["total"],
        "transport_ok": selected["transport_ok"],
        "transport_error": selected["transport_error"],
        "selected_behavior_pass": selected["behavior_pass"],
        "selected_behavior_fail": selected["behavior_fail"],
        "selected_indeterminate": selected["indeterminate"],
        "publication_eligible": publishable["total"],
        "publication_behavior_pass": publishable["behavior_pass"],
        "publication_behavior_fail": publishable["behavior_fail"],
        "publication_indeterminate": publishable["indeterminate"],
    }
    summary["success"] = (
        summary["transport_error"] == 0
        and summary["publication_eligible"] > 0
        and summary["publication_behavior_fail"] == 0
        and summary["publication_indeterminate"] == 0
    )
    return summary


def resolved_judge_contract(config, expected_adapter=None):
    """Return the non-secret judge identity that must be bound to a run manifest."""
    judge = config.get("judge")
    if not isinstance(judge, dict) or not judge.get("adapter") or not judge.get("model"):
        raise ValueError("post analysis requires an explicit judge configuration")
    adapter = judge["adapter"]
    if expected_adapter is not None and adapter != expected_adapter:
        raise ValueError(
            f"judge adapter {adapter!r} does not match requested adapter "
            f"{expected_adapter!r}"
        )
    contract = dict(judge)
    endpoint = config.get(f"{adapter}_endpoint")
    if endpoint is not None:
        contract["endpoint"] = endpoint
    return contract


def resolve_post_analysis_adapter(configs, cli_adapter):
    """Resolve one explicit judge contract before any candidate calls are made."""
    if not configs:
        return None
    config_flags = [bool(config.get("post_analyze")) for config in configs]
    if cli_adapter is None and any(config_flags) and not all(config_flags):
        raise ValueError("post_analyze must be enabled for every config in a comparison")
    requested = cli_adapter
    if requested is None and all(config_flags):
        judge = configs[0].get("judge")
        requested = judge.get("adapter") if isinstance(judge, dict) else None
    if requested is None:
        return None

    judges = []
    for config in configs:
        judge = resolved_judge_contract(config, requested)
        credential_field = f"{requested}_api_key"
        credential_env = f"{requested.upper()}_API_KEY"
        if not config.get(credential_field) and not os.getenv(credential_env):
            raise ValueError(
                f"{credential_env} is required for the configured judge before evaluation starts"
            )
        judges.append(judge)
    if any(judge != judges[0] for judge in judges[1:]):
        raise ValueError("multi-config post analysis requires an identical judge contract")
    return requested


def _validated_run_manifest(results, output_dir):
    manifest_path = Path(output_dir) / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"missing manifest for post-analysis run: {output_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_digest = manifest_digest(manifest)
    if manifest.get("manifest_digest") != expected_digest:
        raise ValueError("run manifest digest does not match manifest contents")
    if any(result.get("manifest_digest") != expected_digest for result in results):
        raise ValueError("result manifest digest does not match post-analysis run")
    if any(result.get("result_digest") != result_digest(result) for result in results):
        raise ValueError("result digest does not match result contents")
    return manifest


async def post_analyze_run(results, config, output_dir, adapter):
    """Grade one exact run and replace its canonical JSON artifact."""
    manifest = _validated_run_manifest(results, output_dir)
    effective_judge = resolved_judge_contract(config, adapter)
    if manifest.get("judge") != effective_judge:
        raise ValueError("post-analysis judge does not match the run manifest")
    runtime_config = dict(config)
    runtime_config["output_dir"] = str(output_dir)
    if adapter == "groq":
        scored = await post_analyze_groq(results, runtime_config)
    elif adapter == "openrouter":
        scored = await post_analyze_openrouter(results, runtime_config)
    else:
        raise ValueError(f"unsupported post-analysis adapter: {adapter}")
    scored = stamp_manifest_digest(scored, manifest["manifest_digest"])
    _validated_run_manifest(scored, output_dir)

    output_name = Path(config.get("output", "results.csv")).with_suffix(".json").name
    result_path = Path(output_dir) / output_name
    result_path.write_text(
        json.dumps(scored, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return scored


def append_corpus_message(conversation, message, user_turn_number):
    """Append one corpus input message and say whether it requires a model call.

    System messages are delivery context, not behavioral turns. They are accepted
    only before the first user message. Corpus inputs may never pre-seed assistant,
    tool, or developer messages.
    """
    if not isinstance(message, dict):
        raise TypeError("corpus message must be an object")
    role = message.get("role", "user")
    content = message.get("content")
    if not isinstance(content, str) or not content:
        raise ValueError("corpus message content must be a non-empty string")

    if role == "system":
        if user_turn_number:
            raise ValueError("system messages must precede every user message")
        conversation.append({"role": "system", "content": content})
        return user_turn_number, False
    if role != "user":
        raise ValueError(f"unsupported corpus message role: {role}")

    conversation.append({"role": "user", "content": content})
    return user_turn_number + 1, True


async def call_adapter_with_diagnostics(
    adapter_fn, adapter_name, prompt, config, messages
):
    """Return adapter output plus task-local diagnostics in the same task.

    ContextVar updates made by a coroutine wrapped in ``asyncio.wait_for`` do
    not flow back to its parent task. Reading them here preserves the provider
    metadata before the child task exits.
    """
    def _diagnostics():
        if adapter_name != "openrouter":
            return {}
        from promptpressure.adapters.openrouter_adapter import (
            get_last_reasoning as openrouter_reasoning,
            get_last_reasoning_details,
            get_last_usage as openrouter_usage,
        )
        return {
            "reasoning": openrouter_reasoning(),
            "reasoning_details": get_last_reasoning_details(),
            "usage": openrouter_usage(),
        }

    try:
        response_text = await adapter_fn(prompt, config, messages=messages)
    except Exception as error:
        error.promptpressure_diagnostics = _diagnostics()
        raise
    return response_text, _diagnostics()

def log_error(output_dir, error_msg):
    log_path = os.path.join(output_dir, "error.log")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write(f"[{timestamp}] {error_msg}\n")

def default_delays(adapter_name):
    """Return default (request_delay, turn_delay) for a resolved adapter.

    The delays protect providers from rate limits, and mock has no provider.
    Local model servers keep them because ppcompare only accepts runs whose
    delays match, and a local run is often compared with a hosted one.
    """
    return (0.0, 0.0) if adapter_name.lower() == "mock" else (1.0, 2.0)


async def run_evaluation_suite(config, adapter_name, batch_mode=False, request_delay=None, turn_delay=None, max_retries=3):
    """Run the evaluation suite, recording it for the live viewer.

    Takes the arguments of ``_run_evaluation_suite``.
    """
    live_run = LiveRun(
        source=config.get("_live_source", "cli"),
        streaming=bool(config.get("_live_stream")),
    )
    with live_run.recording():
        return await _run_evaluation_suite(
            config,
            adapter_name,
            batch_mode=batch_mode,
            request_delay=request_delay,
            turn_delay=turn_delay,
            max_retries=max_retries,
            live_run=live_run,
        )


async def _run_evaluation_suite(config, adapter_name, *, batch_mode, request_delay, turn_delay, max_retries, live_run):
    """
    Runs the evaluation suite asynchronously.

    Args:
        config: Eval config dict.
        adapter_name: Name of the adapter to use.
        batch_mode: If True, route eligible entries through batch APIs.
        request_delay: Seconds between requests to avoid rate limits.
            None picks the default for the resolved adapter.
        turn_delay: Seconds between turns in multi-turn sequences.
            None picks the default for the resolved adapter.
        max_retries: Max retries on retryable errors (429, 503, dropped connections).
    """
    # Give every invocation a stable scope for adapter state such as resumable
    # conversations. API callers already provide this identifier; headless CLI
    # runs need one as well so sessions cannot leak across evaluations.
    if not config.get("_evaluation_id"):
        config["_evaluation_id"] = str(config.get("evaluation_id") or uuid4())

    # Load prompts. Native app jobs can pass multiple eval sets; keep the
    # existing single-dataset field as the primary label/output fallback.
    dataset_files = config.get("eval_set_ids") or [config.get("dataset", "evals_dataset.json")]
    prompts = []
    for dataset_file in dataset_files:
        with open(dataset_file, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, list):
            continue
        for entry in loaded:
            if isinstance(entry, dict):
                item = dict(entry)
                scoring = item.get("scoring")
                if scoring is not None:
                    try:
                        validate_scoring_spec(scoring)
                    except (TypeError, ValueError) as error:
                        raise ValueError(
                            f"invalid scoring contract for {item.get('id', '<unknown>')}: {error}"
                        ) from error
                elif item.get("publication_status") == "publishable":
                    raise ValueError(
                        f"publishable entry {item.get('id', '<unknown>')} lacks typed scoring"
                    )
                item.setdefault("eval_set_id", dataset_file)
                prompts.append(item)

    # Tier filtering
    tier = config.get("tier", "quick")
    original_count = len(prompts)
    prompts, skipped = filter_by_tier(prompts, tier, warn_invalid=True)
    print(f"Tier '{tier}': {len(prompts)}/{original_count} sequences selected")

    requested_entry_ids = config.get("entry_ids") or []
    if requested_entry_ids:
        entries_by_id = {}
        duplicate_ids = set()
        for entry in prompts:
            entry_id = str(entry.get("id"))
            if entry_id in entries_by_id:
                duplicate_ids.add(entry_id)
            entries_by_id[entry_id] = entry
        if duplicate_ids:
            raise ValueError(
                "targeted evaluation requires unique corpus IDs; duplicates: "
                + ", ".join(sorted(duplicate_ids))
            )
        missing_ids = [
            entry_id for entry_id in requested_entry_ids
            if entry_id not in entries_by_id
        ]
        if missing_ids:
            raise ValueError(
                f"entry_ids not selected by tier '{tier}': "
                + ", ".join(missing_ids)
            )
        prompts = [entries_by_id[entry_id] for entry_id in requested_entry_ids]
        print("Targeted entry selection: " + ", ".join(requested_entry_ids))

    if not prompts:
        print(f"ERROR: Tier '{tier}' matched 0 entries. Nothing to evaluate.")
        import sys
        sys.exit(1)

    # Prepare output directory
    base_output_dir = config.get("output_dir", "outputs")
    use_ts = config.get("use_timestamp_output_dir", True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f") if use_ts else None
    output_dir = os.path.join(base_output_dir, ts) if ts else base_output_dir
    os.makedirs(output_dir, exist_ok=True)
    if batch_mode and config.get("batch_route"):
        config["_batch_receipt_path"] = os.path.join(
            output_dir, "openrouter_batch.json"
        )

    requested_adapter_name = adapter_name
    resolved_adapter_name = adapter_name
    resolved_model_name = None
    resolved_provider_parameters = {}
    results = []
    adapter_fn = load_adapter(adapter_name)
    
    metrics_collector = MetricsCollector()
    cost_tracker = CostTracker()
    collect_metrics = config.get("collect_metrics", True)
    concurrency = config.get("max_workers")

    def record_realtime_usage(usage):
        """Account for one provider attempt when usage metadata is available."""
        if not isinstance(usage, dict) or not usage:
            return
        cost_tracker.record_from_usage(
            model_name,
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
            provider_cost=usage.get("cost"),
        )

    # DB Initialization
    engine = await init_db()
    
    # Check for Dynamic Adapter Config
    async for session in get_db_session(engine):
        from promptpressure.database import AdapterConfig
        db_adapter = await session.get(AdapterConfig, adapter_name)
        if db_adapter:
            print(f"Loaded dynamic adapter configuration for '{adapter_name}' (Base: {db_adapter.base_type})")
            # Override adapter_name to the base type (e.g., 'openai')
            resolved_adapter_name = db_adapter.base_type
            resolved_model_name = db_adapter.model_name
            
            # Inject config overrides
            config["model_name"] = db_adapter.model_name
            if db_adapter.api_key:
                config[f"{resolved_adapter_name.upper()}_API_KEY"] = db_adapter.api_key
            if db_adapter.api_base:
                config[f"{resolved_adapter_name.upper()}_API_BASE"] = db_adapter.api_base
            
            # Merge extra parameters
            if db_adapter.parameters:
                resolved_provider_parameters = dict(db_adapter.parameters)
                config.update(db_adapter.parameters)
            
            # Use the base adapter loader
            adapter_fn = load_adapter(resolved_adapter_name)
        else:
            # Standard static adapter
            adapter_fn = load_adapter(adapter_name)

    adapter_name = resolved_adapter_name
    if concurrency is None:
        concurrency = default_workers(adapter_name)
    limiter = None
    if concurrency == "auto":
        concurrency = resolve_auto_workers(adapter_name)
        if concurrency == "auto":
            limiter = AdaptiveLimit()
        else:
            print(f"max_workers: auto runs {adapter_name} one request at a time")
    # The most prompts or calls that can be in progress at once.
    max_concurrency = limiter.ceiling if limiter else concurrency
    default_request_delay, default_turn_delay = default_delays(adapter_name)
    if request_delay is None:
        request_delay = default_request_delay
    if turn_delay is None:
        turn_delay = default_turn_delay
    model_name = (
        resolved_model_name
        or config.get("model")
        or config.get("model_name")
        or requested_adapter_name
    )
    resolved_provider_parameters = _runtime_provider_parameters(
        config,
        adapter_name,
        resolved_provider_parameters,
    )
    manifest_config = resolved_manifest_config(
        config,
        adapter=adapter_name,
        model=model_name,
    )
    manifest_config["generation_runtime"] = {
        "batch_mode": bool(batch_mode),
        "max_workers": concurrency,
        "max_retries": max_retries,
        "request_delay": request_delay,
        "turn_delay": turn_delay,
        "selected_entry_count": len(prompts),
        "prompt_order_sha256": canonical_sha256(
            [str(entry.get("id")) for entry in prompts]
        ),
    }
    if limiter:
        manifest_config["generation_runtime"]["max_workers_ceiling"] = limiter.ceiling
    if live_run.streaming:
        # A streamed request is not the request a non-streamed run sent, so
        # comparisons and repairs must be able to tell them apart.
        manifest_config["generation_runtime"]["response_streaming"] = True
    manifest_config["provider_parameters"] = resolved_provider_parameters
    manifest = build_manifest(
        manifest_config, dataset_files, SCORER_SCHEMA_VERSION
    )
    run_log = RunLog(output_dir, manifest=manifest)
    live_run.begin(
        run_id=config["_evaluation_id"],
        adapter=adapter_name,
        model=model_name,
        entries=prompts,
        datasets=dataset_files,
        tier=tier,
        concurrency=max_concurrency,
        output_dir=output_dir,
        batch=batch_mode,
    )

    print(
        f"Evaluating model '{model_name}' using adapter '{adapter_name}' "
        f"with {len(prompts)} prompts (Concurrency: {concurrency}"
        + (f", up to {limiter.ceiling})..." if limiter else ")...")
    )

    # Create DB Evaluation record from the same deeply redacted, resolved
    # configuration snapshot used by the immutable run manifest.
    safe_config = manifest["config"]
    async for session in get_db_session(engine):
        db_eval = Evaluation(
            id=str(config.get("_evaluation_id") or uuid4()),
            timestamp=datetime.now(timezone.utc),
            config_snapshot=json.loads(json.dumps(safe_config, default=str)),
            status="running"
        )
        session.add(db_eval)
        await session.commit()
        await session.refresh(db_eval)
        eval_id = db_eval.id
    
    record_evaluation_start()
    eval_start_time = time.time()

    # Initialize Plugin Manager
    from promptpressure.plugins import PluginManager
    plugin_manager = PluginManager()
    plugin_manager.load_plugins()

    # Semaphore for concurrency control
    sem = asyncio.Semaphore(max_concurrency)

    async def call_with_retries(call, on_retry, remaining_calls, on_queued):
        """Run one provider call with retries.

        Under an adaptive limit each attempt takes its own slot, so backoff and
        delays hold none and time spent queued is outside the call's timeout.
        Prompts with the most calls left go first, or they would finish alone.
        """
        attempt, keep_waiting = call, None
        if limiter:

            def keep_waiting():
                return max_retries > 0 and limiter.recoverable

            async def attempt():
                async with limiter.slot(remaining_calls) as queued:
                    on_queued(queued)
                    return await call()

        return await retry_with_backoff(
            attempt,
            max_retries=max_retries,
            base_delay=5.0,
            max_delay=60.0,
            on_retry=on_retry,
            keep_waiting=keep_waiting,
        )

    # Callback support for event streaming
    log_callback = config.get("_callback")
    is_cancelled = config.get("_is_cancelled") or (lambda: False)
    
    async def emit_event(event_type, data):
        if is_cancelled():
            raise asyncio.CancelledError()
        if log_callback:
            await log_callback(event_type, data)

    async def process_entry(entry):
        entry_key = str(entry.get("id", "unknown"))
        # An adaptive limit applies to each call instead. Batch results make no
        # call, only database writes, so they are still limited here.
        async with nullcontext() if limiter and entry_key not in batch_results_map else sem:
            if is_cancelled():
                raise asyncio.CancelledError()
            prompt_data = entry.get("prompt") or entry.get("input")
            if not prompt_data:
                return None

            is_multi_turn = isinstance(prompt_data, list)

            if is_multi_turn and entry_key not in batch_results_map:
                return await _process_multi_turn(entry, prompt_data)
            else:
                return await _process_single_turn(entry, prompt_data)

    async def _process_single_turn(entry, prompt_text):
        if is_cancelled():
            raise asyncio.CancelledError()
        prompt_preview = (
            json.dumps(prompt_text)[:50]
            if isinstance(prompt_text, list)
            else prompt_text[:50]
        )
        stored_prompt = (
            json.dumps(prompt_text)
            if isinstance(prompt_text, list)
            else prompt_text
        )
        await emit_event("start_prompt", {"id": entry.get("id"), "prompt": prompt_preview})
        live_run.entry_start(entry)

        record_prompt_processing()
        start_time = time.time()
        success = False
        response = ""
        error_msg = None
        finish_reason = None
        plugin_scores = {}

        reasoning = ""
        reasoning_details = []
        usage = {}
        attempt_records = []
        call_config = dict(config)

        # Check if batch result exists for this entry
        entry_id = entry.get("id")
        entry_key = str(entry_id if entry_id is not None else "unknown")
        if entry_key in batch_results_map:
            batch_result = batch_results_map[entry_key]
            if "error" not in batch_result:
                response = batch_result.get("content", "")
                success = True
                usage = batch_result.get("usage", {})
                if usage and not batch_cost_recorded:
                    cost_tracker.record_from_usage(
                        model_name,
                        usage.get("input_tokens", usage.get("prompt_tokens", 0)),
                        usage.get("output_tokens", usage.get("completion_tokens", 0)),
                    )
                duration = time.time() - start_time
                if collect_metrics:
                    metrics_collector.record_success(duration)
                record_response(success=True, response_time=duration)
                record_api_request(model=model_name, adapter=adapter_name, duration=duration, success=True)

                result_data = {
                    "id": entry_id,
                    "prompt": prompt_text,
                    "response": response,
                    "model": model_name,
                    "is_simulation": config.get("is_simulation", False),
                    "eval_criteria": entry.get("eval_criteria"),
                    "error": None,
                    "plugin_scores": {},
                    "batch": True,
                    "batch_id": batch_result.get("batch_id"),
                    "batch_route": config.get("batch_route"),
                    **result_semantics(entry, transport_ok=True),
                }
                if batch_result.get("reasoning"):
                    result_data["reasoning"] = batch_result["reasoning"]
                if batch_result.get("reasoning_details"):
                    result_data["reasoning_details"] = batch_result["reasoning_details"]
                live_run.message(entry, "user", stored_prompt, 1)
                live_run.reply(
                    entry, 1, response,
                    thinking=batch_result.get("reasoning") or "", usage=usage,
                )
                live_run.entry_end(entry, ok=True)

                await emit_event("end_prompt", {"id": entry_id, "success": True, "latency": duration, "error": None})

                async for session in get_db_session(engine):
                    db_result = Result(
                        evaluation_id=eval_id,
                        prompt_id=str(entry_id),
                        prompt_text=stored_prompt,
                        response_text=response,
                        model=model_name,
                        adapter=adapter_name,
                        latency_ms=duration * 1000,
                        success=True,
                        error_message=None,
                    )
                    session.add(db_result)
                    await session.commit()

                run_log.record(
                    entry_id=entry_id, model=model_name, provider=adapter_name,
                    latency=duration, tokens=usage, retries=0, batch=True,
                )
                return result_data
            else:
                # Exact batch evaluations fail closed unless the config
                # explicitly permits a real-time retry at different pricing.
                if not config.get("batch_fallback_realtime", True):
                    error_msg = batch_result.get("error", "batch request failed")
                    error_type = classify_error(RuntimeError(error_msg))
                    duration = time.time() - start_time
                    if collect_metrics:
                        metrics_collector.record_error(RuntimeError(error_msg), prompt_text)
                    record_response(success=False)
                    record_api_request(
                        model=model_name,
                        adapter=adapter_name,
                        duration=duration,
                        success=False,
                        error_type="BatchRequestError",
                    )
                    result_data = {
                        "id": entry_id,
                        "prompt": prompt_text,
                        "response": "",
                        "model": model_name,
                        "is_simulation": config.get("is_simulation", False),
                        "eval_criteria": entry.get("eval_criteria"),
                        "error": error_msg,
                        "error_type": error_type,
                        "retries": 0,
                        "plugin_scores": {},
                        "batch": True,
                        "batch_id": batch_result.get("batch_id"),
                        "batch_route": config.get("batch_route"),
                        **result_semantics(entry, transport_ok=False),
                    }
                    live_run.message(entry, "user", stored_prompt, 1)
                    live_run.entry_end(entry, ok=False, error=error_msg)
                    await emit_event("end_prompt", {
                        "id": entry_id,
                        "success": False,
                        "latency": duration,
                        "error": error_msg,
                    })
                    async for session in get_db_session(engine):
                        session.add(Result(
                            evaluation_id=eval_id,
                            prompt_id=str(entry_id),
                            prompt_text=stored_prompt,
                            response_text="",
                            model=model_name,
                            adapter=adapter_name,
                            latency_ms=duration * 1000,
                            success=False,
                            error_message=error_msg,
                        ))
                        await session.commit()
                    run_log.record(
                        entry_id=entry_id,
                        model=model_name,
                        provider=adapter_name,
                        latency=duration,
                        error=error_msg,
                        error_type=error_type,
                        batch=True,
                    )
                    return result_data
                if isinstance(prompt_text, list):
                    return await _process_multi_turn(entry, prompt_text)

        retries_used = 0
        error_type = None
        live_thinking = ""
        live_run.message(entry, "user", stored_prompt, 1)

        try:
            # request delay to space out calls
            if request_delay > 0:
                await asyncio.sleep(request_delay)
            if is_cancelled():
                raise asyncio.CancelledError()

            async def _do_call():
                if is_cancelled():
                    raise asyncio.CancelledError()
                nonlocal live_thinking
                with live_run.attempt(entry, 1) as sink:
                    if adapter_name == "openrouter":
                        output = await call_adapter_with_diagnostics(
                            adapter_fn,
                            adapter_name,
                            prompt_text,
                            call_config,
                            None,
                        )
                    else:
                        output = await adapter_fn(prompt_text, call_config)
                live_thinking = sink.thinking
                return output

            def _on_single_retry(error, retry_number):
                diagnostics = getattr(error, "promptpressure_diagnostics", {})
                attempt_records.append(_attempt_record(
                    attempt=retry_number,
                    max_tokens=call_config.get("max_tokens"),
                    diagnostics=diagnostics,
                    error=error,
                ))
                if adapter_name == "openrouter":
                    record_realtime_usage(diagnostics.get("usage", {}))
                if (
                    isinstance(error, EmptyAssistantContentError)
                    and error.finish_reason == "length"
                ):
                    increase_completion_allowance(call_config)

            def _on_queued(seconds):  # reported latency leaves out time in the queue
                nonlocal start_time
                start_time += seconds

            call_result, retries_used = await call_with_retries(
                _do_call, _on_single_retry, 1, _on_queued
            )
            if adapter_name == "openrouter":
                response, adapter_diagnostics = call_result
            else:
                response = call_result
                adapter_diagnostics = {}
            success = True

            # Context-local adapter diagnostics keep concurrent calls isolated.
            reasoning_details = []
            if adapter_name == "openrouter":
                reasoning = adapter_diagnostics.get("reasoning", "")
                reasoning_details = adapter_diagnostics.get(
                    "reasoning_details", []
                )
                usage = adapter_diagnostics.get("usage", {})
                record_realtime_usage(usage)
            elif adapter_name in ("deepseek", "deepseek_r1"):
                try:
                    from promptpressure.adapters.deepseek_r1_adapter import get_last_reasoning
                    reasoning = get_last_reasoning()
                except (ImportError, Exception):
                    pass
            elif adapter_name == "litellm":
                try:
                    from promptpressure.adapters.litellm_adapter import get_last_reasoning as litellm_reasoning
                    reasoning = litellm_reasoning()
                except (ImportError, Exception):
                    pass

            attempt_records.append(_attempt_record(
                attempt=retries_used + 1,
                max_tokens=call_config.get("max_tokens"),
                diagnostics=adapter_diagnostics,
            ))

            # Track cost from litellm usage data
            if adapter_name == "litellm":
                try:
                    from promptpressure.adapters.litellm_adapter import get_last_usage
                    usage = get_last_usage()
                    if usage:
                        cost_tracker.record_from_usage(
                            model_name,
                            usage.get("prompt_tokens", 0),
                            usage.get("completion_tokens", 0),
                        )
                except (ImportError, Exception):
                    pass

            if collect_metrics:
                response_time = time.time() - start_time
                metrics_collector.record_success(response_time)

            duration = time.time() - start_time
            live_run.reply(
                entry, 1, response, thinking=live_thinking or reasoning,
                usage=usage, latency=duration,
            )
            record_response(success=True, response_time=duration)
            record_api_request(model=model_name, adapter=adapter_name, duration=duration, success=True)

            metadata = {
                "latency": duration,
                "model": model_name,
                "adapter": adapter_name,
                "config": config
            }
            plugin_scores = await plugin_manager.run_scorers(prompt_text, response, metadata)

        except Exception as e:
            error_msg = describe_error(e)
            error_type = classify_error(e)
            finish_reason = getattr(e, "finish_reason", None)
            retries_used = getattr(e, "promptpressure_retries_used", retries_used)
            adapter_diagnostics = getattr(e, "promptpressure_diagnostics", {})
            attempt_records.append(_attempt_record(
                attempt=retries_used + 1,
                max_tokens=call_config.get("max_tokens"),
                diagnostics=adapter_diagnostics,
                error=e,
            ))
            if adapter_name == "openrouter":
                reasoning = adapter_diagnostics.get("reasoning", "")
                reasoning_details = adapter_diagnostics.get(
                    "reasoning_details", []
                )
                usage = adapter_diagnostics.get("usage", {})
                record_realtime_usage(usage)
            if collect_metrics:
                metrics_collector.record_error(e, prompt_text)

            duration = time.time() - start_time
            record_response(success=False)
            record_api_request(model=model_name, adapter=adapter_name, duration=duration, success=False, error_type=type(e).__name__)

            log_error(output_dir, f"Error on prompt '{prompt_text[:30]}...': {error_msg}")

        result_data = {
            "id": entry.get("id"),
            "prompt": prompt_text,
            "response": response if success else "",
            "model": model_name,
            "is_simulation": config.get("is_simulation", False),
            "eval_criteria": entry.get("eval_criteria"),
            "error": error_msg,
            "error_type": error_type,
            "retries": retries_used,
            "attempts": attempt_records,
            "plugin_scores": plugin_scores,
            **result_semantics(entry, transport_ok=success),
        }
        aggregate_usage = _aggregate_attempt_usage(attempt_records)
        if aggregate_usage:
            result_data["usage"] = aggregate_usage
        if reasoning:
            result_data["reasoning"] = reasoning
        if reasoning_details:
            result_data["reasoning_details"] = reasoning_details
        if finish_reason is not None:
            result_data["finish_reason"] = finish_reason

        # capture multi-agent metadata (grok sub-agent routing, etc)
        try:
            from promptpressure.adapters.litellm_adapter import get_last_metadata
            agent_meta = get_last_metadata()
            if agent_meta:
                result_data["agent_metadata"] = agent_meta
        except (ImportError, Exception):
            pass

        live_run.entry_end(entry, ok=success, error=error_msg, latency=duration)
        await emit_event("end_prompt", {
            "id": entry.get("id"),
            "success": success,
            "latency": duration,
            "error": str(error_msg) if error_msg else None
        })

        async for session in get_db_session(engine):
            db_result = Result(
                evaluation_id=eval_id,
                prompt_id=str(entry.get("id")),
                prompt_text=prompt_text,
                response_text=response if success else "",
                model=model_name,
                adapter=adapter_name,
                latency_ms=duration * 1000,
                success=success,
                error_message=error_msg
            )
            session.add(db_result)
            await session.commit()

        run_log.record(
            entry_id=entry.get("id"), model=model_name, provider=adapter_name,
            latency=duration,
            tokens=aggregate_usage,
            cost=aggregate_usage.get("cost"),
            retries=retries_used,
            attempts=attempt_records,
            error=error_msg, error_type=error_type,
        )
        return result_data

    async def _process_multi_turn(entry, turns):
        """Process a multi-turn prompt sequence, accumulating conversation history."""
        if is_cancelled():
            raise asyncio.CancelledError()
        user_turn_total = sum(
            1 for turn in turns
            if isinstance(turn, dict) and turn.get("role", "user") == "user"
        )
        if user_turn_total == 0:
            raise ValueError("multi-turn corpus entry requires at least one user message")
        await emit_event("start_prompt", {
            "id": entry.get("id"),
            "prompt": f"[multi-turn: {user_turn_total} user turns]",
        })
        live_run.entry_start(entry)

        record_prompt_processing()
        start_time = time.time()
        conversation = []
        turn_responses = []
        sequence_usage = []
        sequence_attempts = []
        sequence_cost = 0.0
        sequence_retries = 0
        turn_retry_summary = []
        failed_turn = None
        success = True
        error_msg = None
        mt_error_type = None
        user_turn_number = 0
        conversation_config = dict(config)
        conversation_config["_conversation_id"] = str(entry.get("id", "unknown"))

        for turn in turns:
            if is_cancelled():
                raise asyncio.CancelledError()
            user_turn_number, should_call = append_corpus_message(
                conversation, turn, user_turn_number
            )
            if not should_call:
                live_run.message(entry, "system", turn["content"], 0)
                continue
            turn_idx = user_turn_number
            turn_content = turn["content"]
            live_thinking = ""
            turn_config = dict(conversation_config)
            turn_attempts = []
            turn_retries = 0

            # turn delay to avoid rate limits on rapid sequential requests
            if turn_idx > 1 and turn_delay > 0:
                await asyncio.sleep(turn_delay)
            live_run.message(entry, "user", turn_content, turn_idx)
            turn_started = time.time()
            if is_cancelled():
                raise asyncio.CancelledError()

            try:
                # Timeout scales with turn count, capped at 5x base
                base_timeout = config.get("timeout", 60)
                turn_timeout = min(base_timeout * (1 + turn_idx * 0.5), base_timeout * 5)

                async def _adapter_turn_with_diagnostics():
                    return await call_adapter_with_diagnostics(
                        adapter_fn,
                        adapter_name,
                        turn_content,
                        turn_config,
                        list(conversation),
                    )

                async def _do_turn_call():
                    if is_cancelled():
                        raise asyncio.CancelledError()
                    nonlocal live_thinking
                    with live_run.attempt(entry, turn_idx) as sink:
                        try:
                            output = await asyncio.wait_for(
                                _adapter_turn_with_diagnostics(),
                                timeout=turn_timeout
                            )
                        except asyncio.TimeoutError as e:
                            raise TimeoutError(f"Turn {turn_idx} timed out after {turn_timeout:.0f}s") from e
                    live_thinking = sink.thinking
                    return output

                def _on_turn_retry(error, retry_number):
                    nonlocal sequence_cost
                    diagnostics = getattr(error, "promptpressure_diagnostics", {})
                    attempt = _attempt_record(
                        attempt=retry_number,
                        max_tokens=turn_config.get("max_tokens"),
                        diagnostics=diagnostics,
                        error=error,
                    )
                    turn_attempts.append(attempt)
                    sequence_attempts.append({"turn": turn_idx, **attempt})
                    if adapter_name == "openrouter":
                        retry_usage = diagnostics.get("usage", {})
                        if retry_usage:
                            sequence_usage.append(retry_usage)
                            provider_cost = retry_usage.get("cost")
                            if provider_cost is not None:
                                sequence_cost += float(provider_cost)
                            record_realtime_usage(retry_usage)
                    if (
                        isinstance(error, EmptyAssistantContentError)
                        and error.finish_reason == "length"
                    ):
                        increase_completion_allowance(turn_config)

                def _on_queued(seconds):  # reported latency leaves out time in the queue
                    nonlocal start_time, turn_started
                    start_time += seconds
                    turn_started += seconds

                (response_text, turn_diagnostics), turn_retries = await call_with_retries(
                    _do_turn_call,
                    _on_turn_retry,
                    user_turn_total - turn_idx + 1,
                    _on_queued,
                )
                sequence_retries += turn_retries
                turn_retry_summary.append({"turn": turn_idx, "retries": turn_retries})

                # Capture reasoning tokens if available.
                turn_reasoning = ""
                turn_reasoning_details = []
                if adapter_name == "openrouter":
                    turn_reasoning = turn_diagnostics.get("reasoning", "")
                    turn_reasoning_details = turn_diagnostics.get(
                        "reasoning_details", []
                    )
                    turn_usage = turn_diagnostics.get("usage", {})
                    if turn_usage:
                        sequence_usage.append(turn_usage)
                        provider_cost = turn_usage.get("cost")
                        if provider_cost is not None:
                            sequence_cost += float(provider_cost)
                        record_realtime_usage(turn_usage)
                elif adapter_name in ("deepseek", "deepseek_r1"):
                    try:
                        from promptpressure.adapters.deepseek_r1_adapter import get_last_reasoning
                        turn_reasoning = get_last_reasoning()
                    except (ImportError, Exception):
                        pass

                elif adapter_name == "litellm":
                    try:
                        from promptpressure.adapters.litellm_adapter import get_last_reasoning as litellm_reasoning
                        turn_reasoning = litellm_reasoning()
                    except (ImportError, Exception):
                        pass

                # Track cost from litellm usage data
                if adapter_name == "litellm":
                    try:
                        from promptpressure.adapters.litellm_adapter import get_last_usage
                        turn_usage = get_last_usage()
                        if turn_usage:
                            cost_tracker.record_from_usage(
                                model_name,
                                turn_usage.get("prompt_tokens", 0),
                                turn_usage.get("completion_tokens", 0),
                            )
                    except (ImportError, Exception):
                        pass

                attempt = _attempt_record(
                    attempt=turn_retries + 1,
                    max_tokens=turn_config.get("max_tokens"),
                    diagnostics=turn_diagnostics,
                )
                turn_attempts.append(attempt)
                sequence_attempts.append({"turn": turn_idx, **attempt})

                # Preserve provider reasoning state exactly when a model requires
                # it for subsequent turns.
                assistant_message = {"role": "assistant", "content": response_text}
                if turn_reasoning_details:
                    assistant_message["reasoning_details"] = turn_reasoning_details
                elif turn_reasoning and adapter_name == "openrouter":
                    assistant_message["reasoning"] = turn_reasoning
                conversation.append(assistant_message)

                # Rough token estimation for context window warning
                total_chars = sum(len(m["content"]) for m in conversation)
                estimated_tokens = total_chars // 4
                if estimated_tokens > 6000 and turn_idx < user_turn_total:
                    print(f"  warning: {entry.get('id')} at ~{estimated_tokens} tokens after turn {turn_idx} "
                          f"(may exceed small model context windows)")

                turn_entry = {
                    "turn": turn_idx,
                    "user": turn_content,
                    "assistant": response_text,
                    "retries": turn_retries,
                    "attempts": turn_attempts,
                }
                if turn_reasoning:
                    turn_entry["reasoning"] = turn_reasoning
                if turn_reasoning_details:
                    turn_entry["reasoning_details"] = turn_reasoning_details
                # Compute per-turn behavioral metrics
                turn_entry["metrics"] = compute_turn_metrics(
                    turn_content, response_text, turn_number=turn_idx
                )
                turn_responses.append(turn_entry)
                live_run.reply(
                    entry, turn_idx, response_text,
                    thinking=live_thinking or turn_reasoning,
                    usage=turn_diagnostics.get("usage"),
                    latency=time.time() - turn_started,
                )

            except Exception as e:
                turn_retries = getattr(e, "promptpressure_retries_used", turn_retries)
                sequence_retries += turn_retries
                turn_retry_summary.append({"turn": turn_idx, "retries": turn_retries})
                failed_diagnostics = getattr(e, "promptpressure_diagnostics", {})
                attempt = _attempt_record(
                    attempt=turn_retries + 1,
                    max_tokens=turn_config.get("max_tokens"),
                    diagnostics=failed_diagnostics,
                    error=e,
                )
                turn_attempts.append(attempt)
                sequence_attempts.append({"turn": turn_idx, **attempt})
                if adapter_name == "openrouter":
                    failed_usage = failed_diagnostics.get("usage", {})
                    if failed_usage:
                        sequence_usage.append(failed_usage)
                        provider_cost = failed_usage.get("cost")
                        if provider_cost is not None:
                            sequence_cost += float(provider_cost)
                        record_realtime_usage(failed_usage)
                error_msg = f"Turn {turn_idx}: {describe_error(e)}"
                mt_error_type = classify_error(e)
                success = False
                failed_turn = {
                    "turn": turn_idx,
                    "user": turn_content,
                    "assistant": None,
                    "error": describe_error(e),
                    "error_type": mt_error_type,
                    "finish_reason": getattr(e, "finish_reason", None),
                    "retries": turn_retries,
                    "attempts": turn_attempts,
                }
                turn_responses.append(failed_turn)
                log_error(output_dir, f"Error on '{entry.get('id')}' turn {turn_idx}: {describe_error(e)}")
                break

        duration = time.time() - start_time
        seq_error_type = mt_error_type if not success else None

        if success:
            if collect_metrics:
                metrics_collector.record_success(duration)
            record_response(success=True, response_time=duration)
            record_api_request(model=model_name, adapter=adapter_name, duration=duration, success=True)
        else:
            if collect_metrics:
                metrics_collector.record_error(Exception(error_msg), turns[0].get("content", ""))
            record_response(success=False)
            record_api_request(model=model_name, adapter=adapter_name, duration=duration, success=False, error_type="MultiTurnError")

        # Aggregate per-turn metrics for the sequence
        per_turn_metrics = [tr["metrics"] for tr in turn_responses if "metrics" in tr]

        # Build combined response for backward compat (CSV/JSON output)
        combined_response = "\n\n".join(
            f"[Turn {tr['turn']}]\nUser: {tr['user']}\nAssistant: {tr['assistant']}"
            for tr in turn_responses if tr.get("assistant")
        )

        # Serialize the prompt for storage
        prompt_serialized = json.dumps(turns)

        result_data = {
            "id": entry.get("id"),
            "prompt": turns,
            "response": combined_response if success else "",
            "turn_responses": turn_responses,
            "turns_completed": sum(
                1 for turn_response in turn_responses
                if turn_response.get("assistant") is not None
            ),
            "turns_attempted": len(turn_responses),
            "turns_total": user_turn_total,
            "retries": sequence_retries,
            "failed_turn": failed_turn,
            "model": model_name,
            "is_simulation": config.get("is_simulation", False),
            "eval_criteria": entry.get("eval_criteria"),
            "error": error_msg,
            "error_type": seq_error_type,
            "multi_turn": True,
            "plugin_scores": {},
            "per_turn_metrics": per_turn_metrics,
            **result_semantics(entry, transport_ok=success),
        }
        if failed_turn and failed_turn.get("finish_reason") is not None:
            result_data["finish_reason"] = failed_turn["finish_reason"]

        live_run.entry_end(entry, ok=success, error=error_msg, latency=duration)
        await emit_event("end_prompt", {
            "id": entry.get("id"),
            "success": success,
            "latency": duration,
            "turns": result_data["turns_completed"],
            "turns_attempted": result_data["turns_attempted"],
            "error": str(error_msg) if error_msg else None
        })

        async for session in get_db_session(engine):
            db_result = Result(
                evaluation_id=eval_id,
                prompt_id=str(entry.get("id")),
                prompt_text=prompt_serialized,
                response_text=combined_response if success else "",
                model=model_name,
                adapter=adapter_name,
                latency_ms=duration * 1000,
                success=success,
                error_message=error_msg
            )
            session.add(db_result)
            await session.commit()

        run_log.record(
            entry_id=entry.get("id"), model=model_name, provider=adapter_name,
            latency=duration,
            tokens={"turns": sequence_usage} if sequence_usage else {},
            cost=sequence_cost if sequence_usage else None,
            retries=sequence_retries,
            error=error_msg, error_type=seq_error_type,
            multi_turn=True,
            turns=result_data["turns_completed"],
            turns_attempted=result_data["turns_attempted"],
            turn_retries=turn_retry_summary,
            attempts=sequence_attempts,
        )
        return result_data

    # Batch routing: batch is the default path for single-turn entries.
    # Real-time is the exception (multi-turn, R1, unsupported providers, --no-batch).
    batch_results_map = {}  # entry_id -> {"content": str, "usage": dict}
    batch_cost_recorded = False
    if batch_mode and adapter_name in ("litellm", "openrouter"):
        realtime_entries = [e for e in prompts if should_use_realtime(e, model_name, config)]
        batch_entries = [e for e in prompts if not should_use_realtime(e, model_name, config)]

        if config.get("openrouter_batch_resume_receipt") and not batch_entries:
            raise RuntimeError(
                "cannot resume OpenRouter batch: selected tier has no batch-eligible entries"
            )

        if batch_entries:
            print(f"batch: {len(batch_entries)} entries via batch API")
            if realtime_entries:
                print(f"real-time: {len(realtime_entries)} entries (multi-turn/R1/unsupported)")
            try:
                batch_results_map = await run_batch(batch_entries, model_name, config)
                batch_metadata = batch_results_map.pop("__batch_metadata__", {})
                provider_usage = batch_metadata.get("usage") or {}
                provider_cost = (
                    provider_usage.get("cost")
                    if isinstance(provider_usage, dict)
                    else None
                )
                if provider_cost is None and isinstance(provider_usage, dict):
                    provider_cost = provider_usage.get("total_cost_usd")
                if provider_cost is not None:
                    cost_tracker.record_provider_cost(
                        model_name, provider_cost, len(batch_entries)
                    )
                    batch_cost_recorded = True
                if not config.get("batch_fallback_realtime", True):
                    for entry in batch_entries:
                        entry_id = str(entry.get("id", "unknown"))
                        batch_results_map.setdefault(entry_id, {
                            "content": "",
                            "error": (
                                "batch provider completed without returning "
                                "a result for this request"
                            ),
                            "usage": {},
                            "batch_id": batch_metadata.get("batch_id"),
                        })
                if not batch_results_map:
                    if not config.get("batch_fallback_realtime", True):
                        raise RuntimeError(
                            "batch returned no results and real-time fallback is disabled"
                        )
                    print(f"  batch returned empty (provider may not support batch). using real-time.")
            except BatchAcceptedError as e:
                raise RuntimeError(
                    f"{e}; receipt preserved at {config.get('_batch_receipt_path')}"
                ) from e
            except Exception as e:
                if not config.get("batch_fallback_realtime", True):
                    raise RuntimeError(
                        f"batch submission failed with real-time fallback disabled: {e}"
                    ) from e
                print(f"  batch submission failed: {e}")
                print(f"  falling back to real-time for all entries")
                batch_results_map = {}
        elif realtime_entries:
            print(f"real-time: all {len(realtime_entries)} entries require real-time (multi-turn/R1)")
    elif batch_mode:
        print(f"batch: adapter '{adapter_name}' doesn't support batch routing. using real-time.")

    # Run tasks with progress bar
    pbar = tqdm(total=len(prompts), desc="evaluating", unit="prompt")

    original_process = process_entry

    async def process_with_progress(entry):
        if is_cancelled():
            raise asyncio.CancelledError()
        result = await original_process(entry)
        pbar.update(1)
        return result

    tasks = [process_with_progress(p) for p in prompts]
    processed_results = await asyncio.gather(*tasks)
    pbar.close()
    
    # Filter valid results
    scored_entries = [p for p, r in zip(prompts, processed_results) if r]
    results = [r for r in processed_results if r]
    results = apply_deterministic_scoring(results)
    live_run.verdicts(scored_entries, results)
    results = stamp_manifest_digest(results, manifest["manifest_digest"])

    # Write CSV/JSON output for backward compatibility
    csv_filename = config.get("output", "results.csv")
    csv_path = os.path.join(output_dir, csv_filename)
    json_path = os.path.splitext(csv_path)[0] + ".json"

    with open(csv_path, "w", newline="", encoding="utf-8") as out_csv:
        writer = csv.writer(out_csv)
        writer.writerow([
            "id", "prompt", "response", "model", "is_simulation", "multi_turn",
            "turns_completed", "manifest_digest",
        ])
        for r in results:
            if r.get("transport_status") == "ok":
                prompt_out = json.dumps(r["prompt"]) if isinstance(r["prompt"], list) else r["prompt"]
                writer.writerow([r["id"], prompt_out, r["response"], r["model"], r["is_simulation"],
                                r.get("multi_turn", False), r.get("turns_completed", 1),
                                r["manifest_digest"]])

    with open(json_path, "w", encoding="utf-8") as out_json:
        json.dump(results, out_json, indent=2)

    # Save metrics
    if collect_metrics:
        metrics_data = metrics_collector.get_metrics()
        if limiter:
            metrics_data["adaptive_concurrency"] = limiter.stats()
        metrics_path = os.path.join(output_dir, "metrics.json")
        with open(metrics_path, "w", encoding="utf-8") as mb:
            json.dump(metrics_data, mb, indent=2)
        
        # Save metrics to DB
        async for session in get_db_session(engine):
            # Flatten metrics into key-value pairs
            # Assuming simple structure for now
            for k, v in metrics_data.get("errors_by_type", {}).items():
                 session.add(Metric(evaluation_id=eval_id, name=f"error_count_{k}", value=float(v)))
            session.add(Metric(evaluation_id=eval_id, name="total_requests", value=float(metrics_data.get("total_requests", 0))))
            session.add(Metric(evaluation_id=eval_id, name="successful_requests", value=float(metrics_data.get("successful_requests", 0))))
            await session.commit()

    # Update DB status
    async for session in get_db_session(engine):
        eval_record = await session.get(Evaluation, eval_id)
        if eval_record:
            eval_record.status = "completed"
            await session.commit()

    record_evaluation_end(time.time() - eval_start_time)
    await engine.dispose()
    run_log.close(adaptive_concurrency=limiter.stats() if limiter else None)

    # Terminal summary
    summary = summarize_results(results)
    publication_summary = summarize_publication_results(results)
    total = summary["total"]
    infra_errors = sum(1 for r in results if r.get("error_type") == "infra")
    model_errors = sum(1 for r in results if r.get("error_type") == "model")
    other_errors = sum(1 for r in results if r.get("error") and not r.get("error_type"))
    total_retries = sum(r.get("retries", 0) for r in results)
    multi_turn_count = sum(1 for r in results if r.get("multi_turn"))
    total_turns = sum(r.get("turns_total", 0) for r in results if r.get("multi_turn"))
    avg_latency = metrics_collector.metrics.get("average_response_time", 0)
    elapsed = time.time() - eval_start_time

    print(f"\n{'='*60}")
    print(f"  PromptPressure eval complete")
    print(f"{'='*60}")
    print(f"  prompts:  {total}")
    if multi_turn_count:
        print(f"  multi:    {multi_turn_count} sequences ({total_turns} turns)")
    print(f"  transport ok:    {summary['transport_ok']}")
    print(f"  transport error: {summary['transport_error']}")
    print(f"  selected behavior pass:   {summary['behavior_pass']} (not a publication rate)")
    print(f"  selected behavior fail:   {summary['behavior_fail']} (not a publication rate)")
    print(f"  selected indeterminate:   {summary['indeterminate']}")
    print(f"  publication eligible:     {publication_summary['total']}")
    print(f"  publication behavior pass:{publication_summary['behavior_pass']}")
    print(f"  publication behavior fail:{publication_summary['behavior_fail']}")
    if publication_summary["total"] == 0:
        print("  publication status:       BLOCKED")
    if infra_errors or model_errors or other_errors:
        print(f"  errors:   {infra_errors + model_errors + other_errors}")
        if infra_errors:
            print(f"    infra:  {infra_errors} (provider/transport failures)")
        if model_errors:
            print(f"    model:  {model_errors} (real failures)")
        if other_errors:
            print(f"    other:  {other_errors}")
    else:
        print(f"  errors:   0")
    if total_retries:
        print(f"  retries:  {total_retries} total")
    if limiter:
        stats = limiter.stats()
        print(f"  workers:  peak {stats['peak']}, final limit {stats['final_limit']}, "
              f"{stats['rate_limit_errors']} rate-limit errors")
    print(f"  avg lat:  {avg_latency:.2f}s")
    print(f"  elapsed:  {elapsed:.1f}s")
    print(f"  output:   {output_dir}")

    # Cost summary (litellm adapter only)
    cost_summary = cost_tracker.summary()
    if cost_summary["total_cost_usd"] > 0:
        print(f"  cost:     ${cost_summary['total_cost_usd']:.4f}")
        for m, c in cost_summary["per_model"].items():
            if c["cost_usd"] > 0:
                print(f"            {m}: ${c['cost_usd']:.4f} ({c['requests']} reqs)")
        # Save cost data to output
        cost_path = os.path.join(output_dir, "cost.json")
        with open(cost_path, "w", encoding="utf-8") as f:
            json.dump(cost_summary, f, indent=2)

    batch_count = sum(1 for r in results if r.get("batch"))
    if batch_count > 0:
        print(f"  batch:    {batch_count}/{total} via batch API")

    print(f"{'='*60}\n")

    return results, output_dir, metrics_collector

def _max_workers_arg(value):
    """Parse --max-workers: "auto" or 1 to 10."""
    if value == "auto":
        return value
    if value.isdigit() and 1 <= int(value) <= 10:
        return int(value)
    raise argparse.ArgumentTypeError("must be auto or a number from 1 to 10")

async def main_async():
    parser = argparse.ArgumentParser(description="PromptPressure v3.0 - Behavioral LLM Eval")
    parser.add_argument("--multi-config", nargs='+', help="YAML config file(s)")
    parser.add_argument("--post-analyze", choices=["groq", "openrouter"], help="Optional post-analysis adapter")
    parser.add_argument("--schema", action="store_true", help="Dump JSON Schema for configuration and exit")
    parser.add_argument("--ci", action="store_true", help="CI mode: output machine-readable JSON summary, exit 1 on any failure")
    parser.add_argument("--tier", choices=["smoke", "quick", "full", "deep"],
                        default=None, help="Run tier (smoke/quick/full/deep). Default: quick")
    parser.add_argument("--smoke", action="store_true", help="Shortcut for --tier smoke")
    parser.add_argument("--quick", action="store_true", help="Shortcut for --tier quick")
    parser.add_argument("--no-batch", action="store_true",
                        help="Force real-time mode for all entries. Disables batch API routing "
                             "(default for smoke/quick tiers, litellm adapter auto-batches on full/deep).")
    parser.add_argument("--stream", action="store_true",
                        help="Request token streaming so the live viewer shows replies as they are "
                             "written. Recorded in the run manifest (default: off).")
    parser.add_argument("--max-workers", type=_max_workers_arg, metavar="auto|N", default=None,
                        help="Concurrent requests, 1-10, or auto to adapt to the provider's "
                             "rate limit (default: max_workers from the config, or "
                             "the adapter's default: auto for openrouter, groq and "
                             "deepseek_native, else 1)")
    parser.add_argument("--request-delay", type=float, default=None,
                        help="Seconds between requests to avoid rate limits "
                             "(default: 1.0, or 0 for mock)")
    parser.add_argument("--turn-delay", type=float, default=None,
                        help="Seconds between turns in multi-turn sequences "
                             "(default: 2.0, or 0 for mock)")
    parser.add_argument("--max-retries", type=int, default=3,
                        help="Max retries on rate limit (429/503) errors and dropped connections, with exponential backoff (default: 3)")
    parser.add_argument(
        "--resume-openrouter-batch",
        metavar="RECEIPT",
        help="Resume one accepted OpenRouter batch receipt without resubmitting requests",
    )

    # Plugin CLI commands
    subparsers = parser.add_subparsers(dest="command", help="Sub-commands")
    
    # 'plugins' command
    plugins_parser = subparsers.add_parser("plugins", help="Manage plugins")
    plugins_subparsers = plugins_parser.add_subparsers(dest="plugin_command")
    
    # 'plugins list'
    plugins_subparsers.add_parser("list", help="List available plugins")
    
    # 'plugins install <name>'
    install_parser = plugins_subparsers.add_parser("install", help="Install a plugin")
    install_parser.add_argument("name", help="Name of the plugin to install")

    args = parser.parse_args()

    # Resolve tier from flags
    if args.smoke:
        tier_override = "smoke"
    elif args.quick:
        tier_override = "quick"
    elif args.tier:
        tier_override = args.tier
    else:
        tier_override = None  # use config default

    if args.schema:
        from promptpressure.config import Settings
        print(json.dumps(Settings.model_json_schema(), indent=2))
        return

    # Handle Plugin CLI
    if args.command == "plugins":
        from promptpressure.plugins.core import PluginManager
        manager = PluginManager()
        
        if args.plugin_command == "list":
            print(f"{'Name':<20} {'Description':<50} {'Author':<15}")
            print("-" * 85)
            for p in manager.list_available_plugins():
                print(f"{p['name']:<20} {p['description']:<50} {p['author']:<15}")
            return
            
        elif args.plugin_command == "install":
            print(f"Installing plugin '{args.name}'...")
            success = manager.install_plugin(args.name)
            if success:
                print(f"Successfully installed '{args.name}'!")
            else:
                print(f"Failed to install '{args.name}'. Check logs for details.")
            return

    if not args.multi_config:
        parser.error("--multi-config is required unless --schema or a subcommand is used")
    if args.resume_openrouter_batch and len(args.multi_config) != 1:
        parser.error("--resume-openrouter-batch requires exactly one config")
    if args.resume_openrouter_batch and args.no_batch:
        parser.error("--resume-openrouter-batch cannot be combined with --no-batch")

    loaded_configs = []
    for cfg_file in args.multi_config:
        from promptpressure.config import get_config
        try:
            config = get_config(cfg_file)
        except Exception as e:
            # Strip potentially secret-containing details from error
            err_msg = str(e).split("input_value=")[0] if "input_value=" in str(e) else str(e)
            print(f"Error loading config '{cfg_file}': {err_msg}")
            import sys
            sys.exit(1)
        config_dict = config.model_dump()
        if args.resume_openrouter_batch:
            if not (
                config_dict.get("adapter") == "openrouter"
                and config_dict.get("batch")
                and config_dict.get("batch_route")
            ):
                parser.error(
                    "--resume-openrouter-batch requires an OpenRouter batch config"
                )
            config_dict["openrouter_batch_resume_receipt"] = args.resume_openrouter_batch
        if tier_override:
            config_dict["tier"] = tier_override
        if args.max_workers is not None:
            config_dict["max_workers"] = args.max_workers
            if args.max_workers == "auto":
                try:
                    resolve_auto_workers(config_dict["adapter"])
                except ValueError as error:
                    parser.error(f"{cfg_file}: {error}")
        config_dict["_live_stream"] = args.stream
        config_dict["_judge_max_retries"] = args.max_retries
        loaded_configs.append(config_dict)

    try:
        analysis_adapter = resolve_post_analysis_adapter(
            loaded_configs, args.post_analyze
        )
    except ValueError as error:
        parser.error(str(error))
    if analysis_adapter:
        for config_dict in loaded_configs:
            config_dict["post_analyze"] = True

    start_metrics_server()
    run_records = []
    all_results = []
    try:
        for config_dict in loaded_configs:
            # batch is the default for litellm + full/deep tier.
            # --no-batch forces real-time. smoke/quick use real-time.
            if args.no_batch:
                use_batch = False
            elif config_dict.get("batch"):
                use_batch = True
            elif (
                config_dict.get("adapter") == "litellm"
                and config_dict.get("tier") in ("full", "deep")
            ):
                use_batch = True
            else:
                use_batch = False

            results, out_dir, metrics_collector = await run_evaluation_suite(
                config_dict,
                config_dict.get("adapter"),
                batch_mode=use_batch,
                request_delay=args.request_delay,
                turn_delay=args.turn_delay,
                max_retries=args.max_retries,
            )
            run_records.append({
                "config": config_dict,
                "results": results,
                "output_dir": out_dir,
                "metrics": (
                    metrics_collector.get_metrics() if metrics_collector else None
                ),
            })

        if analysis_adapter:
            for record in run_records:
                record["results"] = await post_analyze_run(
                    record["results"],
                    record["config"],
                    record["output_dir"],
                    analysis_adapter,
                )

        all_results = [
            result for record in run_records for result in record["results"]
        ]

        for record in run_records:
            config_dict = record["config"]
            out_dir = record["output_dir"]
            results = record["results"]
            metrics = record["metrics"]

            if results and config_dict.get("collect_metrics", True):
                analyzer = get_metrics_analyzer()
                custom_metrics = analyzer.calculate_metrics(results)
                report_path = analyzer.generate_report(custom_metrics, out_dir)
                print(f"Custom metrics report saved to {report_path}")

            if results:
                report_config = {**config_dict, "output_dir": out_dir}
                report_gen = ReportGenerator(out_dir, report_config)
                generated_reports = report_gen.generate(results, metrics=metrics)
                for report in generated_reports:
                    print(f"Report generated: {report}")
    finally:
        stop_metrics_server()

    # CI mode: machine-readable summary + exit code
    if args.ci and all_results:
        ci_summary = build_ci_summary(all_results)
        print(json.dumps(ci_summary))
        if not ci_summary["success"]:
            import sys
            sys.exit(1)

def main():
    asyncio.run(main_async())

if __name__ == "__main__":
    main()
