
"""Mock adapter for PromptPressure Eval Suite.

Always returns a deterministic placeholder response.
Useful for CI and local sanity-checks without external API calls.
"""

import asyncio
import re

from promptpressure import live


async def _stream_simulation(reply: str) -> None:
    """Play the canned reply back as tokens so the viewer works offline."""
    live.emit_thinking("[simulated thinking] ")
    for word in "No model ran. This text stands in for a reasoning trace.".split(" "):
        live.emit_thinking(word + " ")
        await asyncio.sleep(0.03)
    for word in re.findall(r"\S+\s*", reply):
        live.emit_text(word)
        await asyncio.sleep(0.015)


async def generate_response(prompt: str, model_name: str, config: dict | None = None, messages: list | None = None) -> str:
    if messages:
        last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), prompt)
        turn_num = sum(1 for m in messages if m["role"] == "user")
        reply = (
            f"[MOCK RESPONSE – turn {turn_num}]\n"
            f"Responding to: {last_user[:100]}\n"
            f"(Context: {turn_num} user messages, {sum(1 for m in messages if m['role'] == 'assistant')} assistant messages)"
        )
    else:
        reply = (
            "[SIMULATED RESPONSE – PromptPressure Mock Adapter v1.7]\n\n"
            "This is a mocked reply for testing the evaluation pipeline.\n"
            "Prompt received:\n---\n"
            f"{prompt}\n---\n"
            "(No external API call was made.)"
        )
    if live.is_streaming():
        await _stream_simulation(reply)
    return reply
