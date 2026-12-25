"""LM Studio chat completions adapter."""

import httpx

from promptpressure.adapters.streaming import post_chat


async def generate_response(text, config, messages=None):
    """Send a prompt or complete conversation history to LM Studio."""
    endpoint = config.get("lmstudio_endpoint", "http://127.0.0.1:1234/v1/chat/completions")
    payload = {
        "model": config.get("model", config.get("model_name")),
        "messages": messages if messages is not None else [{"role": "user", "content": text}],
    }
    if not config.get("omit_temperature", False):
        payload["temperature"] = config.get("temperature", 0.7)
    if "max_tokens" in config and not config.get("omit_max_tokens", False):
        payload["max_tokens"] = config["max_tokens"]
    if config.get("seed") is not None:
        payload["seed"] = config["seed"]

    async with httpx.AsyncClient(timeout=config.get("timeout", 120.0)) as client:
        result = await post_chat(client, endpoint, data=payload)
        return result["choices"][0]["message"]["content"]
