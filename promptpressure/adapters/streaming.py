"""Token streaming shared by the adapters.

Each helper returns exactly what the non-streaming call returns, so adapters
parse one shape either way. When no viewer asked for tokens the original
request is sent unchanged.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Callable, Optional

from promptpressure import live


async def _json_events(client, endpoint: str, headers: Optional[dict], data: dict) -> AsyncIterator[dict]:
    """Yield JSON objects from an SSE or newline-delimited JSON response."""
    async with client.stream("POST", endpoint, headers=headers, json=data) as response:
        if response.status_code >= 400:
            await response.aread()
            response.raise_for_status()
        if "application/json" in response.headers.get("content-type", ""):
            # The server ignored the stream request and sent one whole body.
            yield json.loads(await response.aread())
            return
        async for line in response.aiter_lines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            elif not line.startswith("{"):
                continue  # SSE comments, event names, blank separators
            if line == "[DONE]":
                yield {"done": True}
                return
            if line:
                yield json.loads(line)


def _raise_stream_error(event: dict) -> None:
    error = event.get("error")
    if not error:
        return
    if isinstance(error, dict):
        code = error.get("code") or error.get("type") or "unknown"
        raise RuntimeError(f"provider error mid-stream ({code}): {error.get('message') or error}")
    raise RuntimeError(f"provider error mid-stream: {error}")


def _merge_reasoning_details(merged: list[dict], chunks: Any) -> None:
    """Rejoin streamed reasoning blocks so later turns can send them back."""
    for chunk in chunks if isinstance(chunks, list) else []:
        if not isinstance(chunk, dict):
            continue
        last = merged[-1] if merged else None
        field = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(chunk.get("type"))
        if (
            last is not None and field
            and last.get("type") == chunk.get("type")
            and last.get("index") == chunk.get("index")
        ):
            joined = (last.get(field) or "") + (chunk.get(field) or "")
            last.update({k: v for k, v in chunk.items() if v is not None})
            last[field] = joined
        else:
            merged.append(dict(chunk))


def _message_reasoning(message: dict) -> str:
    return (
        message.get("reasoning_content")
        or message.get("reasoning")
        or message.get("thinking")
        or ""
    )


async def post_chat(client, endpoint: str, *, headers: Optional[dict] = None, data: dict) -> dict:
    """POST an OpenAI-style chat completion and return the full response body."""
    if not live.is_streaming():
        kwargs = {"json": data} if headers is None else {"headers": headers, "json": data}
        response = await client.post(endpoint, **kwargs)
        response.raise_for_status()
        result = response.json()
        choices = result.get("choices") if isinstance(result, dict) else None
        if choices:
            live.emit_thinking(_message_reasoning(choices[0].get("message") or {}))
        return result

    payload = {**data, "stream": True, "stream_options": {"include_usage": True}}
    body: dict[str, Any] = {}
    message: dict[str, Any] = {"role": "assistant"}
    content: list[str] = []
    reasoning: list[str] = []
    details: list[dict] = []
    finish_reason = None
    saw_choice = finished = False
    async for event in _json_events(client, endpoint, headers, payload):
        if event.get("done") is True and len(event) == 1:
            finished = True
            break
        _raise_stream_error(event)
        for key, value in event.items():
            if key not in {"choices", "object"} and value is not None:
                body[key] = value
        choices = event.get("choices") or []
        if not choices:
            continue
        saw_choice = True
        choice = choices[0]
        if "message" in choice:  # whole body, not a chunk
            whole = choice.get("message") or {}
            live.emit_thinking(_message_reasoning(whole))
            live.emit_text(whole.get("content"))
            return event
        delta = choice.get("delta") or {}
        thought = _message_reasoning(delta)
        if thought:
            reasoning.append(thought)
            live.emit_thinking(thought)
        _merge_reasoning_details(details, delta.get("reasoning_details"))
        text = delta.get("content")
        if isinstance(text, str) and text:
            content.append(text)
            live.emit_text(text)
        finish_reason = choice.get("finish_reason") or finish_reason
    if saw_choice and not finished and finish_reason is None:
        raise ConnectionError("connection closed before the reply finished")
    message["content"] = "".join(content)
    if reasoning:
        message["reasoning"] = "".join(reasoning)
    if details:
        message["reasoning_details"] = details
    body["choices"] = (
        [{"index": 0, "message": message, "finish_reason": finish_reason}] if saw_choice else []
    )
    return body


async def post_ollama(client, endpoint: str, *, data: dict) -> dict:
    """POST to Ollama's native chat route, which streams newline-delimited JSON."""
    if not live.is_streaming():
        response = await client.post(endpoint, json=data)
        response.raise_for_status()
        result = response.json()
        live.emit_thinking((result.get("message") or {}).get("thinking"))
        return result
    content: list[str] = []
    thinking: list[str] = []
    last: dict[str, Any] = {}
    async for event in _json_events(client, endpoint, None, {**data, "stream": True}):
        _raise_stream_error(event)
        last = event
        part = event.get("message") or {}
        if part.get("thinking"):
            thinking.append(part["thinking"])
            live.emit_thinking(part["thinking"])
        if part.get("content"):
            content.append(part["content"])
            live.emit_text(part["content"])
    if not last.get("done"):
        raise ConnectionError("connection closed before the reply finished")
    message = {"role": "assistant", "content": "".join(content)}
    if thinking:
        message["thinking"] = "".join(thinking)
    return {**last, "message": message}


def _show_thinking_blocks(message: dict) -> None:
    for block in message.get("content") or []:
        if block.get("type") == "thinking":
            live.emit_thinking(block.get("thinking"))


async def post_anthropic(client, endpoint: str, *, headers: dict, data: dict) -> dict:
    """POST to the Anthropic Messages API and return the full message body."""
    if not live.is_streaming():
        response = await client.post(endpoint, headers=headers, json=data)
        response.raise_for_status()
        result = response.json()
        _show_thinking_blocks(result)
        return result
    result: dict[str, Any] = {}
    blocks: dict[int, dict] = {}
    finished = False
    async for event in _json_events(client, endpoint, headers, {**data, "stream": True}):
        kind = event.get("type")
        if kind == "message":  # whole body, not a stream
            _show_thinking_blocks(event)
            return event
        _raise_stream_error(event)
        if kind == "message_start":
            result = dict(event.get("message") or {})
        elif kind == "content_block_start":
            blocks[event["index"]] = dict(event.get("content_block") or {})
        elif kind == "content_block_delta":
            block = blocks.setdefault(event["index"], {})
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                block["text"] = block.get("text", "") + delta.get("text", "")
                live.emit_text(delta.get("text"))
            elif delta.get("type") == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
                live.emit_thinking(delta.get("thinking"))
        elif kind == "message_delta":
            result.update(event.get("delta") or {})
            result["usage"] = {**(result.get("usage") or {}), **(event.get("usage") or {})}
        elif kind == "message_stop":
            finished = True
    if not finished:
        raise ConnectionError("connection closed before the reply finished")
    result["content"] = [blocks[index] for index in sorted(blocks)]
    return result


async def post_responses(client, endpoint: str, *, headers: dict, data: dict) -> dict:
    """POST to an OpenAI-style Responses API and return the full response body."""
    if not live.is_streaming():
        response = await client.post(endpoint, headers=headers, json=data)
        response.raise_for_status()
        return response.json()
    async for event in _json_events(client, endpoint, headers, {**data, "stream": True}):
        kind = event.get("type")
        if kind is None and "output" in event:  # whole body, not a stream
            return event
        if kind == "response.output_text.delta":
            live.emit_text(event.get("delta"))
        elif kind in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            live.emit_thinking(event.get("delta"))
        elif kind in {"response.completed", "response.incomplete"}:
            return event.get("response") or {}
        elif kind == "response.failed":
            _raise_stream_error(event.get("response") or {"error": "response failed"})
        elif kind == "error":
            raise RuntimeError(f"provider error mid-stream: {event.get('message') or event}")
    raise ConnectionError("connection closed before the reply finished")


def _feed(line: bytes, on_event: Callable[[dict], None]) -> None:
    try:
        event = json.loads(line)
    except ValueError:
        return
    if isinstance(event, dict):
        try:
            on_event(event)
        except (AttributeError, KeyError, TypeError):
            pass  # display only; the adapter parses the full output itself


async def communicate(process, on_event: Callable[[dict], None], **kwargs) -> tuple[bytes, bytes]:
    """``process.communicate`` that also reports JSON output lines.

    Lines are reported as they arrive while streaming, and after the process
    exits otherwise.
    """
    if not live.is_streaming():
        stdout, stderr = await process.communicate(**kwargs)
        for line in (stdout or b"").splitlines():
            _feed(line, on_event)
        return stdout, stderr

    async def write_input() -> None:
        payload = kwargs.get("input")
        if process.stdin is None:
            return
        try:
            if payload:
                process.stdin.write(payload)
                await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the process exited early; its exit code says why

    async def read_output() -> bytes:
        chunks: list[bytes] = []
        tail = b""
        while chunk := await process.stdout.read(65536):
            chunks.append(chunk)
            *lines, tail = (tail + chunk).split(b"\n")
            for line in lines:
                _feed(line, on_event)
        _feed(tail, on_event)
        return b"".join(chunks)

    _, stdout, stderr = await asyncio.gather(
        write_input(), read_output(), process.stderr.read()
    )
    await process.wait()
    return stdout, stderr
