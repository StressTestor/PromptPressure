# adapters/__init__.py
"""
Central adapter loader for PromptPressure Eval Suite.
"""
from .groq_adapter import generate_response as groq_generate_response
from .lmstudio_adapter import generate_response as lmstudio_generate_response
from .mock_adapter import generate_response as mock_generate_response
from .openrouter_adapter import generate_response as openrouter_generate_response
from .ollama_adapter import generate_response as ollama_generate_response
from .claude_code_adapter import generate_response as claude_code_generate_response
from .opencode_go_adapter import generate_response as opencode_go_generate_response
from .codex_adapter import generate_response as codex_generate_response
from .grok_adapter import generate_response as grok_generate_response
from .deepseek_r1_adapter import generate_response as deepseek_r1_generate_response
from .deepseek_adapter import generate_response as deepseek_native_generate_response
from .litellm_adapter import generate_response as litellm_generate_response


def load_adapter(name):
    """
    Returns the adapter function matching the given name.
    Adapter functions have signature:
        async (text:str, config:dict, messages:list|None) -> str
    When messages is provided (multi-turn), text is ignored and
    messages is sent as the full conversation history.
    """
    name_lower = name.lower().replace("-", "_").replace(" ", "_")
    if name_lower == "groq":
        return lambda text, config, messages=None: groq_generate_response(text, config.get("model_name"), config, messages=messages)
    if name_lower == "lmstudio":
        return lmstudio_generate_response
    if name_lower == "mock":
        return lambda text, config, messages=None: mock_generate_response(text, config.get("model_name"), config, messages=messages)
    if name_lower == "openrouter":
        return lambda text, config, messages=None: openrouter_generate_response(text, config.get("model", config.get("model_name")), config, messages=messages)
    if name_lower == "ollama":
        return lambda text, config, messages=None: ollama_generate_response(text, config.get("model_name"), config, messages=messages)
    if name_lower in ("claude_code", "claude"):
        return lambda text, config, messages=None: claude_code_generate_response(text, config.get("model", ""), config, messages=messages)
    if name_lower == "opencode_go":
        return lambda text, config, messages=None: opencode_go_generate_response(text, config.get("model", ""), config, messages=messages)
    if name_lower == "codex":
        return lambda text, config, messages=None: codex_generate_response(text, config.get("model", ""), config, messages=messages)
    if name_lower == "grok":
        return lambda text, config, messages=None: grok_generate_response(text, config.get("model", ""), config, messages=messages)
    if name_lower in ("deepseek_native", "deepseek_chat", "deepseek_api"):
        return lambda text, config, messages=None: deepseek_native_generate_response(text, config.get("model", config.get("model_name")), config, messages=messages)
    if name_lower in ("deepseek_r1", "deepseek"):
        return lambda text, config, messages=None: deepseek_r1_generate_response(text, config.get("model_name", "deepseek/deepseek-r1"), config, messages=messages)
    if name_lower == "litellm":
        return lambda text, config, messages=None: litellm_generate_response(text, config.get("model", config.get("model_name", "claude-sonnet-4-6")), config, messages=messages)
    raise ValueError(f"Unknown adapter: {name}")
