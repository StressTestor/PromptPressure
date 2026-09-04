"""
Batch processing for PromptPressure eval runs.

All batch functions hit provider APIs directly. No litellm proxy dependency.
Same auth pattern as the real-time litellm adapter: env vars per provider.

Batch is the default path for all single-turn eval prompts. Real-time
is the exception, reserved for:
- Multi-turn sequences (each turn depends on previous model response)
- DeepSeek R1 (reasoning token preservation requires real-time)
- Providers without batch API support
- User override via --no-batch

Provider batch support (direct API, no proxy):
- anthropic: api.anthropic.com/v1/messages/batches, 50% off tokens
- xai/grok: api.x.ai/v1/batches (OpenAI-compatible), 50% off tokens
- google/gemini: direct provider batch remains disabled; OpenRouter batch is supported separately.
- openrouter: api/beta/batches with inlined results, 30-day retention
- deepseek: no batch API, real-time only
- groq/ollama/lmstudio: no batch API, real-time only
"""

import os
import json
import io
import asyncio
import hashlib
import re
from pathlib import Path

import httpx


# litellm is optional. only used for cost calculation, not for API calls.
try:
    import litellm
    LITELLM_AVAILABLE = True
except ImportError:
    LITELLM_AVAILABLE = False


# provider batch support registry.
BATCH_PROVIDERS = {
    "anthropic": {
        "status": "active",
        "discount": 0.5,
        "method": "anthropic_batch_api",
        "note": "50% off via api.anthropic.com/v1/messages/batches (direct)",
    },
    "google": {
        "status": "none",
        "discount": 1.0,
        "method": None,
        "note": "batchGenerateContent exists but undocumented request format. uses parallel real-time.",
    },
    "xai": {
        "status": "active",
        "discount": 0.5,
        "method": "xai_batch_api",
        "note": "50% off via api.x.ai/v1/batches (direct)",
    },
    "openrouter": {
        "status": "active",
        "discount": 0.5,
        "method": "openrouter_batch_api",
        "note": "50% off via openrouter.ai/api/beta/batches; inputs and results retained 30 days.",
    },
    "deepseek": {
        "status": "none",
        "discount": 1.0,
        "method": None,
        "note": "no native batch API. real-time only.",
    },
}


class BatchAcceptedError(RuntimeError):
    """Polling failed after a provider accepted a billable batch."""

    def __init__(self, batch_id, message):
        self.batch_id = batch_id
        super().__init__(f"OpenRouter batch {batch_id} was accepted but could not be polled: {message}")

# model name -> provider mapping for batch routing
_MODEL_PROVIDER_MAP = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    "gemini": "google",
    "grok": "xai",
    "xai": "xai",
    "deepseek": "deepseek",
    "gpt": "openrouter",
    "llama": "openrouter",
    "openrouter": "openrouter",
}


class CostTracker:
    """Tracks per-model cost using litellm's pricing data."""

    def __init__(self):
        self.costs = {}

    def record(self, model, response):
        """Record a request and its cost from a litellm response or raw usage dict.

        Request counts are tracked even when litellm is unavailable; only the
        cost figure depends on litellm's pricing data (it stays 0 without it).
        """
        if model not in self.costs:
            self.costs[model] = {"input_cost": 0.0, "output_cost": 0.0, "total": 0.0, "requests": 0}
        self.costs[model]["requests"] += 1

        if not LITELLM_AVAILABLE:
            return

        try:
            usage = None
            if hasattr(response, "usage"):
                usage = response.usage
            elif isinstance(response, dict) and "usage" in response:
                usage = response["usage"]

            if usage:
                prompt_tokens = getattr(usage, "prompt_tokens", None) or usage.get("prompt_tokens", 0)
                completion_tokens = getattr(usage, "completion_tokens", None) or usage.get("completion_tokens", 0)

                cost = litellm.completion_cost(
                    model=model,
                    prompt=str(prompt_tokens),
                    completion=str(completion_tokens),
                )
                self.costs[model]["total"] += cost
        except Exception:
            pass

    def record_from_usage(
        self,
        model,
        prompt_tokens,
        completion_tokens,
        provider_cost=None,
    ):
        """Record a request and its cost from raw token counts.

        Prefer an authoritative provider-reported cost when supplied. Otherwise,
        request counts are tracked even when litellm is unavailable; only the
        cost figure depends on litellm's pricing data (it stays 0 without it).
        """
        if model not in self.costs:
            self.costs[model] = {"input_cost": 0.0, "output_cost": 0.0, "total": 0.0, "requests": 0}
        self.costs[model]["requests"] += 1

        if provider_cost is not None:
            self.costs[model]["total"] += float(provider_cost)
            return

        if not LITELLM_AVAILABLE:
            return

        try:
            cost = litellm.completion_cost(
                model=model,
                prompt=str(prompt_tokens),
                completion=str(completion_tokens),
            )
            self.costs[model]["total"] += cost
        except Exception:
            pass

    def record_provider_cost(self, model, total_cost, requests):
        """Record an authoritative provider-reported aggregate batch cost."""
        if model not in self.costs:
            self.costs[model] = {"input_cost": 0.0, "output_cost": 0.0, "total": 0.0, "requests": 0}
        self.costs[model]["requests"] += int(requests)
        self.costs[model]["total"] += float(total_cost)

    def summary(self):
        """Return cost summary dict."""
        total = sum(v["total"] for v in self.costs.values())
        return {
            "per_model": {k: {"cost_usd": round(v["total"], 6), "requests": v["requests"]}
                          for k, v in self.costs.items()},
            "total_cost_usd": round(total, 6),
        }


def get_provider_for_model(model_name):
    """Resolve which provider a model routes through."""
    model_lower = (model_name or "").lower()
    for prefix, provider in _MODEL_PROVIDER_MAP.items():
        if prefix in model_lower:
            return provider
    return None


def get_batch_support(model_name, provider_override=None):
    """Get batch support info for a model.

    Returns (status, provider_info) tuple.
    """
    provider = provider_override or get_provider_for_model(model_name)
    if provider and provider in BATCH_PROVIDERS:
        info = BATCH_PROVIDERS[provider]
        return info["status"], info
    return "unknown", {"status": "unknown", "discount": 1.0, "method": None, "note": "provider not in registry"}


def entry_messages(entry):
    """Return the provider messages for an independent batch request."""
    prompt = entry.get("prompt") or entry.get("input")
    if isinstance(prompt, list):
        return [dict(message) for message in prompt if isinstance(message, dict)]
    return [{"role": "user", "content": prompt or ""}]


def is_dependent_sequence(entry):
    """True when later user turns depend on model output from earlier turns."""
    prompt = entry.get("prompt") or entry.get("input")
    if not isinstance(prompt, list):
        return False
    return sum(
        1 for message in prompt
        if isinstance(message, dict) and message.get("role", "user") == "user"
    ) > 1


def should_use_realtime(entry, model_name, config=None):
    """Determine if an entry must use real-time instead of batch.

    Returns True (force real-time) for:
    - Multi-turn sequences
    - DeepSeek R1 models
    - Providers without active batch support
    """
    prompt = entry.get("prompt") or entry.get("input")
    if not prompt:
        return True

    openrouter_batch = bool(
        config
        and config.get("adapter") == "openrouter"
        and config.get("batch_route")
    )
    if isinstance(prompt, list):
        # Only OpenRouter's chat-completions batch request accepts a complete
        # message array. The direct Anthropic/xAI builders below accept plain
        # prompts, so preserve their established real-time handling.
        if not openrouter_batch or is_dependent_sequence(entry):
            return True

    model_lower = (model_name or "").lower()
    if "deepseek" in model_lower and ("r1" in model_lower or "reasoner" in model_lower):
        return True

    # OpenRouter batch is opt-in because its catalog route and retention policy
    # must be explicit in the run configuration.
    if get_provider_for_model(model_name) == "openrouter" and not openrouter_batch:
        return True

    provider = "openrouter" if openrouter_batch else None
    status, _ = get_batch_support(model_name, provider_override=provider)
    if status != "active":
        return True

    return False


async def run_batch(entries, model_name, config, litellm_endpoint=None):
    """Route a batch of single-turn entries through the appropriate provider batch API.

    All batch calls go direct to the provider. No litellm proxy involved.
    Falls back to real-time (returns empty dict) if batch isn't supported
    or the submission fails.
    """
    provider = (
        "openrouter"
        if config.get("adapter") == "openrouter" and config.get("batch_route")
        else get_provider_for_model(model_name)
    )
    if provider == "openrouter" and not (
        config.get("adapter") == "openrouter" and config.get("batch_route")
    ):
        return {}
    status, info = get_batch_support(model_name, provider_override=provider)

    if status != "active":
        if status == "pending":
            print(f"  batch: {provider} is batch-capable but on hold ({info['note']})")
        return {}

    method = info.get("method")

    if method == "anthropic_batch_api":
        return await _run_anthropic_batch(entries, model_name, config)
    elif method == "xai_batch_api":
        return await _run_xai_batch(entries, model_name, config)
    elif method == "openrouter_batch_api":
        return await _run_openrouter_batch(entries, model_name, config)
    else:
        print(f"  batch: method '{method}' not implemented for {provider}. falling back to real-time.")
        return {}


# ---------------------------------------------------------------------------
# OpenRouter — openrouter.ai/api/beta/batches (inlined results)
# ---------------------------------------------------------------------------

def _write_openrouter_batch_receipt(config, batch):
    receipt_path = config.get("_batch_receipt_path")
    if not receipt_path:
        return
    path = Path(receipt_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(batch, indent=2), encoding="utf-8")


def _openrouter_request_digest(requests):
    payload = json.dumps(requests, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_openrouter_batch_receipt(path, entries, route, requests=None):
    receipt_path = Path(path)
    try:
        batch = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"could not read OpenRouter batch receipt: {error}") from error
    if not isinstance(batch, dict):
        raise ValueError("OpenRouter batch receipt must contain a JSON object")

    batch_id = batch.get("id")
    if not isinstance(batch_id, str) or not batch_id.startswith("batch-"):
        raise ValueError("OpenRouter batch receipt has no valid batch id")
    if batch.get("endpoint") not in (None, "/v1/chat/completions"):
        raise ValueError("OpenRouter batch receipt targets an unexpected endpoint")

    expected_count = len(entries)
    receipt_count = (batch.get("request_counts") or {}).get("total")
    if not isinstance(receipt_count, int):
        raise ValueError("OpenRouter batch receipt has no authoritative request count")
    if receipt_count != expected_count:
        raise ValueError(
            f"OpenRouter batch receipt contains {receipt_count} requests; expected {expected_count}"
        )

    base_model = route.removesuffix(":batch")
    metadata = batch.get("_promptpressure") or {}
    if metadata:
        if metadata.get("base_model") != base_model or metadata.get("batch_route") != route:
            raise ValueError("OpenRouter batch receipt does not match the configured model route")
        custom_ids = [str(entry.get("id", "unknown")) for entry in entries]
        if metadata.get("custom_ids") != custom_ids:
            raise ValueError("OpenRouter batch receipt does not match the selected evaluation entries")
        if (
            requests is not None
            and metadata.get("request_sha256") != _openrouter_request_digest(requests)
        ):
            raise ValueError("OpenRouter batch receipt does not match the configured requests")
    else:
        # Legacy receipts contain only provider fields. OpenRouter may resolve
        # an alias to a dated snapshot, so accept either the base model or its
        # provider-suffixed snapshot after count and endpoint validation.
        receipt_model = batch.get("model")
        model_pattern = rf"{re.escape(base_model)}(?:-\d{{8}})?"
        if not isinstance(receipt_model, str) or re.fullmatch(model_pattern, receipt_model) is None:
            raise ValueError("OpenRouter batch receipt does not match the configured model")
        custom_ids = [str(entry.get("id", "unknown")) for entry in entries]
        batch["_promptpressure"] = {
            "receipt_version": 1,
            "base_model": base_model,
            "batch_route": route,
            "custom_ids": custom_ids,
            "custom_ids_source": "inferred_on_legacy_resume",
            "request_sha256": _openrouter_request_digest(requests) if requests is not None else None,
            "request_sha256_source": "inferred_on_legacy_resume",
            "legacy_receipt_validation": "endpoint_model_count_only",
        }
    return batch


def _openrouter_terminal_errors(entries, batch_id, status, detail=None):
    message = detail or f"OpenRouter batch {batch_id} {status}"
    return {
        str(entry.get("id", "unknown")): {
            "content": "",
            "error": message,
            "usage": {},
            "batch_id": batch_id,
        }
        for entry in entries
    }


def _parse_openrouter_batch_results(entries, batch):
    batch_id = batch.get("id", "unknown")
    provider_usage = batch.get("usage") or {}
    parsed = {
        "__batch_metadata__": {
            "batch_id": batch_id,
            "usage": provider_usage,
        }
    }
    items = batch.get("results") or []
    if isinstance(items, dict):
        items = list(items.values())

    for item in items:
        if not isinstance(item, dict):
            continue
        custom_id = str(item.get("custom_id", ""))
        if not custom_id:
            continue
        response = item.get("response") or {}
        body = response.get("body") or item.get("body") or {}
        error = item.get("error") or response.get("error") or body.get("error")
        status_code = response.get("status_code") or 200
        if error or status_code >= 400:
            if isinstance(error, dict):
                error = error.get("message") or json.dumps(error, sort_keys=True)
            parsed[custom_id] = {
                "content": "",
                "error": str(error or f"batch request returned HTTP {status_code}"),
                "usage": {},
                "batch_id": batch_id,
            }
            continue

        choices = body.get("choices") or []
        if not choices:
            parsed[custom_id] = {
                "content": "",
                "error": "batch request returned no choices",
                "usage": body.get("usage") or {},
                "batch_id": batch_id,
            }
            continue
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            finish_reason = choices[0].get("finish_reason") or "unknown"
            parsed[custom_id] = {
                "content": "",
                "error": (
                    "batch response returned no assistant content "
                    f"(finish_reason={finish_reason})"
                ),
                "reasoning": message.get("reasoning")
                or message.get("reasoning_content")
                or "",
                "reasoning_details": message.get("reasoning_details") or [],
                "usage": body.get("usage") or {},
                "batch_id": batch_id,
            }
            continue
        parsed[custom_id] = {
            "content": content,
            "reasoning": message.get("reasoning") or message.get("reasoning_content") or "",
            "reasoning_details": message.get("reasoning_details") or [],
            "usage": body.get("usage") or {},
            "batch_id": batch_id,
        }

    for entry in entries:
        custom_id = str(entry.get("id", "unknown"))
        parsed.setdefault(custom_id, {
            "content": "",
            "error": "OpenRouter batch completed without a result for this request",
            "usage": {},
            "batch_id": batch_id,
        })
    return parsed


async def _run_openrouter_batch(entries, model_name, config):
    """Submit independent requests to OpenRouter's asynchronous Batch API."""
    resume_receipt = config.get("openrouter_batch_resume_receipt")
    try:
        api_key = os.getenv("OPENROUTER_API_KEY") or config.get("openrouter_api_key", "")
        if not api_key:
            raise ValueError("Missing OPENROUTER_API_KEY for OpenRouter batch polling")

        batch_endpoint = config.get(
            "openrouter_batch_endpoint", "https://openrouter.ai/api/beta/batches"
        ).rstrip("/")
        route = config.get("batch_route") or f"{model_name}:batch"
        base_model = route.removesuffix(":batch")
        if base_model != model_name.removesuffix(":batch"):
            raise ValueError("OpenRouter batch route does not match the configured model")

        requests = []
        for entry in entries:
            body = {
                "model": base_model,
                "messages": entry_messages(entry),
                "max_tokens": config.get("max_tokens", 4096),
            }
            if not config.get("omit_temperature", False):
                body["temperature"] = config.get("temperature", 0.7)
            if config.get("seed") is not None:
                body["seed"] = config["seed"]
            requests.append({
                "custom_id": str(entry.get("id", "unknown")),
                "body": body,
            })

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/joebeach420/PromptPressure",
            "X-Title": "PromptPressure",
        }
        payload = {
            "endpoint": "/v1/chat/completions",
            "model": base_model,
            "requests": requests,
        }
    except Exception as error:
        if resume_receipt:
            raise BatchAcceptedError("from-receipt", str(error)) from error
        raise

    if resume_receipt:
        try:
            created = _load_openrouter_batch_receipt(
                resume_receipt, entries, route, requests=requests
            )
            batch_id = created["id"]
            _write_openrouter_batch_receipt(config, created)
            print(
                f"  resuming OpenRouter batch: {batch_id} "
                f"({len(requests)} requests; no resubmission)"
            )
            return await _poll_openrouter_batch(
                batch_endpoint, headers, batch_id, entries, config, initial=created
            )
        except Exception as error:
            batch_id = locals().get("batch_id", "from-receipt")
            raise BatchAcceptedError(batch_id, str(error)) from error

    timeout = config.get("timeout", 60)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(batch_endpoint, headers=headers, json=payload)
            response.raise_for_status()
            created = response.json()
        batch_id = created.get("id")
        if not batch_id:
            raise ValueError("OpenRouter batch submission returned no id")
        created["_promptpressure"] = {
            "receipt_version": 1,
            "base_model": base_model,
            "batch_route": route,
            "custom_ids": [str(entry.get("id", "unknown")) for entry in entries],
            "request_sha256": _openrouter_request_digest(requests),
        }
        _write_openrouter_batch_receipt(config, created)
        print(f"  openrouter batch submitted: {batch_id} ({len(requests)} requests, 50% off)")
    except Exception as error:
        if config.get("batch_fallback_realtime", True):
            print(f"  openrouter batch submission failed: {error}. falling back to real-time.")
            return {}
        raise

    try:
        return await _poll_openrouter_batch(
            batch_endpoint, headers, batch_id, entries, config, initial=created
        )
    except Exception as error:
        raise BatchAcceptedError(batch_id, str(error)) from error


async def _poll_openrouter_batch(batch_endpoint, headers, batch_id, entries, config, initial=None):
    poll_interval = config.get("batch_poll_interval", 10)
    max_wait = config.get("batch_timeout", 86400)
    elapsed = 0.0
    batch = initial or {}
    receipt_metadata = batch.get("_promptpressure")

    async with httpx.AsyncClient(timeout=config.get("timeout", 60)) as client:
        while True:
            status = batch.get("status", "")
            _write_openrouter_batch_receipt(config, batch)
            if status == "completed":
                print(f"  batch {batch_id} completed ({elapsed:.0f}s)")
                return _parse_openrouter_batch_results(entries, batch)
            if status in ("failed", "cancelled", "expired"):
                detail = batch.get("error")
                if isinstance(detail, dict):
                    detail = detail.get("message") or json.dumps(detail, sort_keys=True)
                return _openrouter_terminal_errors(entries, batch_id, status, detail)
            if elapsed >= max_wait:
                return _openrouter_terminal_errors(
                    entries, batch_id, "timed out", f"OpenRouter batch {batch_id} timed out after {max_wait}s"
                )

            await asyncio.sleep(poll_interval)
            elapsed += poll_interval
            poll_retries = int(config.get("batch_poll_retries", 4))
            for attempt in range(poll_retries + 1):
                try:
                    response = await client.get(
                        f"{batch_endpoint}/{batch_id}", headers=headers
                    )
                    response.raise_for_status()
                    batch = response.json()
                    if receipt_metadata:
                        batch["_promptpressure"] = receipt_metadata
                    break
                except (httpx.HTTPError, OSError):
                    if attempt >= poll_retries:
                        raise
                    retry_delay = min(2 ** attempt, 30)
                    await asyncio.sleep(retry_delay)
                    elapsed += retry_delay
            completed = (batch.get("request_counts") or {}).get("completed", 0)
            print(f"  batch {batch_id}: {completed}/{len(entries)} done ({elapsed:.0f}s)")


# ---------------------------------------------------------------------------
# Anthropic — api.anthropic.com/v1/messages/batches (direct)
# ---------------------------------------------------------------------------

async def _run_anthropic_batch(entries, model_name, config):
    """Submit single-turn entries to Anthropic batch API directly.

    50% discount on input+output tokens.
    Docs: https://docs.anthropic.com/en/docs/build-with-claude/batch-processing
    """
    api_key = os.getenv("ANTHROPIC_API_KEY") or config.get("litellm_api_key", "")
    if not api_key:
        print("  batch: ANTHROPIC_API_KEY not set. falling back to real-time.")
        return {}

    base_url = "https://api.anthropic.com/v1"

    # resolve model ID
    anthropic_model_map = {
        "claude-sonnet-4-6": "claude-4-sonnet-20250514",
        "claude-opus-4-6": "claude-4-opus-20250514",
    }
    anthropic_model = anthropic_model_map.get(model_name, model_name)
    temperature = config.get("temperature", 0.7)

    # build batch requests in Anthropic's format
    requests = []
    for entry in entries:
        prompt_text = entry.get("prompt") or entry.get("input", "")
        requests.append({
            "custom_id": entry.get("id", "unknown"),
            "params": {
                "model": anthropic_model,
                "max_tokens": 4096,
                "temperature": temperature,
                "messages": [{"role": "user", "content": prompt_text}],
            }
        })

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{base_url}/messages/batches",
                headers=headers,
                json={"requests": requests},
            )
            resp.raise_for_status()
            batch = resp.json()
            batch_id = batch["id"]

        print(f"  anthropic batch submitted: {batch_id} ({len(requests)} requests, 50% off)")
        return await _poll_anthropic_batch(base_url, headers, batch_id, len(requests))

    except Exception as e:
        print(f"  anthropic batch failed: {e}. falling back to real-time.")
        return {}


async def _poll_anthropic_batch(base_url, headers, batch_id, total_requests):
    """Poll Anthropic batch until completion, then fetch results."""
    results = {}
    max_wait = 3600
    poll_interval = 10
    elapsed = 0

    async with httpx.AsyncClient(timeout=60) as client:
        while elapsed < max_wait:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            status_resp = await client.get(
                f"{base_url}/messages/batches/{batch_id}",
                headers=headers,
            )
            status_resp.raise_for_status()
            status = status_resp.json()

            processing_status = status.get("processing_status", "")
            if processing_status == "ended":
                print(f"  batch {batch_id} completed ({elapsed}s)")
                break

            poll_interval = min(poll_interval * 1.5, 60)
            counts = status.get("request_counts", {})
            succeeded = counts.get("succeeded", 0)
            processing = counts.get("processing", 0)
            print(f"  batch {batch_id}: {succeeded}/{total_requests} done, {processing} processing ({elapsed}s)")
        else:
            print(f"  batch {batch_id} timed out after {max_wait}s")
            return results

        # fetch results
        results_resp = await client.get(
            f"{base_url}/messages/batches/{batch_id}/results",
            headers=headers,
        )
        results_resp.raise_for_status()

    # parse JSONL
    for line in results_resp.text.strip().split("\n"):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            custom_id = item.get("custom_id", "")
            result = item.get("result", {})

            if result.get("type") == "succeeded":
                message = result.get("message", {})
                content_blocks = message.get("content", [])
                text = "".join(
                    block.get("text", "")
                    for block in content_blocks
                    if block.get("type") == "text"
                )
                usage = message.get("usage", {})
                results[custom_id] = {"content": text, "usage": usage}
            else:
                error = result.get("error", {})
                results[custom_id] = {
                    "content": "",
                    "error": error.get("message", "batch request failed"),
                    "usage": {},
                }
        except json.JSONDecodeError:
            continue

    return results


# ---------------------------------------------------------------------------
# xAI/Grok — api.x.ai/v1/batches (OpenAI-compatible, direct)
# ---------------------------------------------------------------------------

async def _run_xai_batch(entries, model_name, config):
    """Submit single-turn entries to xAI batch API directly.

    OpenAI-compatible batch format: upload JSONL, create batch, poll, download.
    50% discount on input+output tokens.
    """
    api_key = os.getenv("XAI_API_KEY") or config.get("litellm_api_key", "")
    if not api_key:
        print("  batch: XAI_API_KEY not set. falling back to real-time.")
        return {}

    base_url = "https://api.x.ai/v1"
    temperature = config.get("temperature", 0.7)

    # resolve model ID
    xai_model_map = {
        "grok-4.20-reasoning": "grok-4.20-0309-reasoning",
        "grok-4.20-multi-agent": "grok-4.20-multi-agent-0309",
        "grok-4.20-fast": "grok-4-1-fast-reasoning",
    }
    xai_model = xai_model_map.get(model_name, model_name)

    # build JSONL
    jsonl_lines = []
    for entry in entries:
        prompt_text = entry.get("prompt") or entry.get("input", "")
        jsonl_lines.append(json.dumps({
            "custom_id": entry.get("id", "unknown"),
            "method": "POST",
            "url": "/v1/chat/completions",
            "body": {
                "model": xai_model,
                "temperature": temperature,
                "messages": [{"role": "user", "content": prompt_text}],
            }
        }))

    headers = {"Authorization": f"Bearer {api_key}"}

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            # upload batch file
            upload_resp = await client.post(
                f"{base_url}/files",
                headers=headers,
                files={"file": ("batch.jsonl", io.BytesIO("\n".join(jsonl_lines).encode()), "application/jsonl")},
                data={"purpose": "batch"},
            )
            upload_resp.raise_for_status()
            file_id = upload_resp.json().get("id")

            # create batch
            batch_resp = await client.post(
                f"{base_url}/batches",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "input_file_id": file_id,
                    "endpoint": "/v1/chat/completions",
                    "completion_window": "24h",
                    "name": f"promptpressure-{model_name}",
                },
            )
            batch_resp.raise_for_status()
            batch_id = batch_resp.json().get("id")

        print(f"  xai batch submitted: {batch_id} ({len(entries)} requests, 50% off)")
        return await _poll_openai_compatible_batch(base_url, headers, batch_id, len(entries), "xai")

    except Exception as e:
        print(f"  xai batch failed: {e}. falling back to real-time.")
        return {}


# ---------------------------------------------------------------------------
# Shared: OpenAI-compatible batch polling (used by xAI, future OpenRouter)
# ---------------------------------------------------------------------------

async def _poll_openai_compatible_batch(base_url, headers, batch_id, total_requests, provider_name):
    """Poll an OpenAI-compatible batch endpoint until completion."""
    results = {}
    max_wait = 3600
    poll_interval = 10
    elapsed = 0

    async with httpx.AsyncClient(timeout=60) as client:
        while elapsed < max_wait:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            status_resp = await client.get(
                f"{base_url}/batches/{batch_id}",
                headers=headers,
            )
            status_resp.raise_for_status()
            status = status_resp.json()

            batch_status = status.get("status", "")
            if batch_status == "completed":
                print(f"  batch {batch_id} completed ({elapsed}s)")
                output_file_id = status.get("output_file_id")
                if output_file_id:
                    content_resp = await client.get(
                        f"{base_url}/files/{output_file_id}/content",
                        headers=headers,
                    )
                    content_resp.raise_for_status()

                    for line in content_resp.text.strip().split("\n"):
                        if not line.strip():
                            continue
                        try:
                            item = json.loads(line)
                            custom_id = item.get("custom_id", "")
                            response = item.get("response", {})
                            body = response.get("body", {})
                            choices = body.get("choices", [])
                            if choices:
                                text = choices[0].get("message", {}).get("content", "")
                                usage = body.get("usage", {})
                                results[custom_id] = {"content": text, "usage": usage}
                            else:
                                results[custom_id] = {"content": "", "error": "no choices", "usage": {}}
                        except json.JSONDecodeError:
                            continue
                break
            elif batch_status in ("failed", "cancelled", "expired"):
                print(f"  batch {batch_id} {batch_status} ({elapsed}s)")
                break

            poll_interval = min(poll_interval * 1.5, 60)
            completed = status.get("request_counts", {}).get("completed", 0)
            total = status.get("request_counts", {}).get("total", total_requests)
            print(f"  batch {batch_id}: {completed}/{total} done ({elapsed}s)")
        else:
            print(f"  batch {batch_id} timed out after {max_wait}s")

    return results


# ---------------------------------------------------------------------------
# Multi-model parallel (litellm SDK, no proxy)
# ---------------------------------------------------------------------------

async def run_multi_model_parallel(prompt_text, models, config):
    """Fire the same prompt at multiple models in parallel via litellm SDK.

    Uses litellm.batch_completion_models (Python SDK, not the proxy server).
    """
    if not LITELLM_AVAILABLE:
        raise RuntimeError("litellm not installed. run: pip install 'litellm[proxy]'")

    messages = [{"role": "user", "content": prompt_text}]
    temperature = config.get("temperature", 0.7)

    results = {}
    responses = litellm.batch_completion_models(
        models=models,
        messages=messages,
        temperature=temperature,
    )

    for i, resp in enumerate(responses):
        model = models[i] if i < len(models) else f"model_{i}"
        if hasattr(resp, "choices") and resp.choices:
            content = resp.choices[0].message.content or ""
            usage = {}
            if hasattr(resp, "usage") and resp.usage:
                usage = {
                    "prompt_tokens": resp.usage.prompt_tokens,
                    "completion_tokens": resp.usage.completion_tokens,
                }
            results[model] = {"content": content, "usage": usage}
        elif isinstance(resp, Exception):
            results[model] = {"content": "", "error": str(resp), "usage": {}}
        else:
            results[model] = {"content": str(resp), "usage": {}}

    return results
