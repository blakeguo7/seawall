"""Client for OpenAI's Responses API.

OpenAI's current models call tools only here; in chat completions, which every compatible provider
speaks (see :mod:`seawall.api.openai_client`), they refuse to.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

from seawall.api.client import ApiMessageCompleteEvent, ApiMessageRequest, ApiStreamEvent, ApiTextDeltaEvent
from seawall.api.errors import RequestFailure, cut_off, declined
from seawall.api.openai_client import OpenAICompatibleClient
from seawall.api.replay import keep_original, to_items
from seawall.api.usage import UsageSnapshot
from seawall.engine.messages import ContentBlock, ConversationMessage, ImageBlock, TextBlock, ToolResultBlock, ToolUseBlock


class OpenAIResponsesClient(OpenAICompatibleClient):
    """The same connection, retries and errors as the chat client; other requests and answers."""

    async def _stream_once(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        tools = [_to_tool(tool) for tool in request.tools]
        source = f"openai-responses:{request.model}"
        items, seen = to_items(request.messages, source=source, begin=[request.system_prompt, tools], convert=_to_items)
        params: dict[str, Any] = {
            "model": request.model,
            "input": items,
            "max_output_tokens": request.max_tokens,
            "store": False,  # OpenAI keeps no copy; the reasoning comes back sealed instead
            "stream": True,
        }
        if request.system_prompt:
            params["instructions"] = request.system_prompt
        if tools:
            params["tools"] = tools

        response: Any = None
        async for event in await self._client.responses.create(**params):
            if event.type == "response.output_text.delta":
                yield ApiTextDeltaEvent(text=event.delta)
            elif event.type in ("response.completed", "response.incomplete"):
                response = event.response
            elif event.type == "response.failed":
                error = event.response.error
                raise RequestFailure(f"{error.code}: {error.message}" if error else "the model's answer failed")
            elif event.type == "error":
                raise RequestFailure(f"{event.code}: {event.message}")
        if response is None:
            raise RequestFailure("connection error: the model's answer ended early")

        message = _to_message(response)
        reason = getattr(response.incomplete_details, "reason", None)
        if reason == "content_filter":
            raise declined(reason)
        if reason is not None and (message.tool_uses or not message.text):
            raise cut_off(request.max_tokens)
        originals = [item.to_dict(mode="json", exclude_none=True) for item in response.output]
        if all(item.get("encrypted_content") for item in originals if item["type"] == "reasoning"):
            keep_original(message, source=source, seen=seen, items=originals)
        yield ApiMessageCompleteEvent(message=message, usage=_to_usage(response.usage), stop_reason=reason or "completed")


def _to_tool(tool: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool["name"],
        "description": tool.get("description", ""),
        "parameters": tool.get("input_schema", {}),
        "strict": False,  # the default, strict, takes only schemas in which every field is required
    }


def _to_items(message: ConversationMessage) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [
        {"type": "function_call_output", "call_id": block.tool_use_id, "output": block.content}
        for block in message.content if isinstance(block, ToolResultBlock)
    ]
    if message.role == "assistant":
        if message.text:
            items.append({"role": "assistant", "content": message.text})
        items += [
            {"type": "function_call", "call_id": call.id, "name": call.name, "arguments": json.dumps(call.input)}
            for call in message.tool_uses
        ]
        return items
    content: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, TextBlock) and block.text:
            content.append({"type": "input_text", "text": block.text})
        elif isinstance(block, ImageBlock):
            content.append({"type": "input_image", "image_url": f"data:{block.media_type};base64,{block.data}"})
    return [*items, {"role": "user", "content": content}] if content else items


def _to_message(response: Any) -> ConversationMessage:
    content: list[ContentBlock] = []
    for item in response.output:
        if item.type == "message":
            text = "".join(part.text if part.type == "output_text" else part.refusal for part in item.content)
            if text:
                content.append(TextBlock(text=text))
        elif item.type == "function_call":
            try:
                arguments = json.loads(item.arguments)
            except json.JSONDecodeError:
                arguments = {}
            content.append(ToolUseBlock(id=item.call_id, name=item.name, input=arguments if isinstance(arguments, dict) else {}))
    return ConversationMessage(role="assistant", content=content)


def _to_usage(usage: Any) -> UsageSnapshot:
    """``input_tokens`` includes what was read from the cache and written to it; Seawall counts those separately."""
    if usage is None:
        return UsageSnapshot()
    details = usage.input_tokens_details
    read, written = (int(getattr(details, name, 0) or 0) for name in ("cached_tokens", "cache_write_tokens"))
    return UsageSnapshot(
        input_tokens=max(0, usage.input_tokens - read - written), output_tokens=usage.output_tokens,
        cache_read_input_tokens=read, cache_creation_input_tokens=written,
    )
