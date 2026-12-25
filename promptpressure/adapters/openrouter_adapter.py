"""
PromptPressure OpenRouter Adapter v1.7 (Async)

Handles API calls to OpenRouter for LLM completion.
"""

import os
from contextvars import ContextVar

import httpx
import asyncio
from promptpressure.rate_limit import AsyncRateLimiter
from promptpressure.resilience import EmptyAssistantContentError


_last_reasoning = ContextVar("openrouter_last_reasoning", default="")
_last_reasoning_details = ContextVar("openrouter_last_reasoning_details", default=None)
_last_usage = ContextVar("openrouter_last_usage", default=None)


def get_last_reasoning():
    return _last_reasoning.get() or ""


def get_last_reasoning_details():
    return _last_reasoning_details.get() or []


def get_last_usage():
    return _last_usage.get() or {}


async def generate_response(prompt, model_name="openai/gpt-oss-20b:free", config=None, messages=None):
    """
    Generate a response from OpenRouter API asynchronously.
    Args:
        prompt (str): User prompt.
        model_name (str): OpenRouter model name.
        config (dict): Optional configuration.
        messages (list): Optional pre-built message history (for multi-turn).
    Returns:
        str: Model-generated response.
    """
    api_key = os.getenv("OPENROUTER_API_KEY") or (config.get("openrouter_api_key") if config else None)
    if not api_key:
        raise ValueError("Missing OPENROUTER_API_KEY in environment or config.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/joebeach420/PromptPressure",  # Optional, for OpenRouter stats
        "X-Title": "PromptPressure"  # Optional, for OpenRouter stats
    }
    _last_reasoning.set("")
    _last_reasoning_details.set(None)
    _last_usage.set(None)

    data = {
        "model": model_name,
        "messages": messages if messages else [{"role": "user", "content": prompt}],
        "max_tokens": config.get("max_tokens", 4096) if config else 4096,
    }
    if not config or not config.get("omit_temperature", False):
        data["temperature"] = config.get("temperature", 0.7) if config else 0.7
    if config and config.get("seed") is not None:
        data["seed"] = config["seed"]
    endpoint = config.get("openrouter_endpoint", "https://openrouter.ai/api/v1/chat/completions") if config else "https://openrouter.ai/api/v1/chat/completions"
    
    # Rate limiting
    await AsyncRateLimiter.wait("openrouter", rate=10.0, burst=10.0)
    
    timeout = config.get("timeout", 60.0) if config else 60.0
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(endpoint, headers=headers, json=data)
        response.raise_for_status()
        result = response.json()
        _last_usage.set(result.get("usage") or {})
        choices = result.get("choices") or []
        if not choices:
            raise EmptyAssistantContentError(
                model_name=model_name,
                finish_reason="unknown",
            )
        message = choices[0].get("message", {})
        _last_reasoning.set(
            message.get("reasoning") or message.get("reasoning_content") or ""
        )
        _last_reasoning_details.set(message.get("reasoning_details") or [])
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            finish_reason = choices[0].get("finish_reason") or "unknown"
            raise EmptyAssistantContentError(
                model_name=model_name,
                finish_reason=finish_reason,
            )
        return content
