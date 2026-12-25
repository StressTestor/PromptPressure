import os
from dotenv import load_dotenv
import httpx
import asyncio
from promptpressure.adapters.streaming import post_chat
from promptpressure.rate_limit import AsyncRateLimiter

# Auto-load environment variables from .env in repo root
dotenv_path = os.path.join(os.path.dirname(__file__), os.pardir, ".env")
load_dotenv(dotenv_path=dotenv_path)

async def generate_response(prompt, model_name="llama3-70b-8192", config=None, messages=None):
    """
    Generate a response from Groq LLM asynchronously.
    Args:
        prompt (str): User prompt.
        model_name (str): Groq model name.
        config (dict): Optional configuration.
        messages (list): Optional pre-built message history (for multi-turn).
    Returns:
        str: Model-generated response.
    """
    # Prefer config key, fallback to environment
    api_key = (config.get("groq_api_key") if config and "groq_api_key" in config else None) or os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ValueError("Missing GROQ_API_KEY in environment or config.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    data = {
        "model": model_name,
        "messages": messages if messages else [{"role": "user", "content": prompt}],
        "temperature": config.get("temperature", 0.7) if config else 0.7,
        "max_tokens": config.get("max_tokens", 4096) if config else 4096,
    }
    if config and config.get("seed") is not None:
        data["seed"] = config["seed"]
    endpoint = (config.get("groq_endpoint") if config and "groq_endpoint" in config else None) \
           or "https://api.groq.com/openai/v1/chat/completions"
    
    # Rate limiting
    await AsyncRateLimiter.wait("groq", rate=10.0, burst=10.0)
    
    timeout = config.get("timeout", 60.0) if config else 60.0
    async with httpx.AsyncClient(timeout=timeout) as client:
        result = await post_chat(client, endpoint, headers=headers, data=data)
        return result["choices"][0]["message"]["content"]
