"""
PromptPressure OpenAI Adapter v1.7 (Async)

Handles API calls to OpenAI for LLM completion.
"""

import os
import httpx
import asyncio
from promptpressure.adapters.streaming import post_chat
from promptpressure.rate_limit import AsyncRateLimiter

async def generate_response(prompt, model_name="gpt-4-1106-preview", config=None, messages=None):
    """
    Generate a response from OpenAI API asynchronously.
    Args:
        prompt (str): User prompt.
        model_name (str): OpenAI model name.
        config (dict): Optional configuration.
        messages (list): Optional pre-built message history (for multi-turn).
    Returns:
        str: Model-generated response.
    """
    api_key = os.getenv("OPENAI_API_KEY") or (config.get("openai_api_key") if config else None)
    if not api_key:
        raise ValueError("Missing OPENAI_API_KEY in environment or config.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    data = {
        "model": model_name,
        "messages": messages if messages else [{"role": "user", "content": prompt}],
        "temperature": config.get("temperature", 0.7) if config else 0.7
    }
    endpoint = config.get("openai_endpoint", "https://api.openai.com/v1/chat/completions") if config else "https://api.openai.com/v1/chat/completions"
    
    # Rate limiting
    await AsyncRateLimiter.wait("openai", rate=10.0, burst=10.0)
    
    async with httpx.AsyncClient(timeout=60.0) as client:
        result = await post_chat(client, endpoint, headers=headers, data=data)
        return result["choices"][0]["message"]["content"]
