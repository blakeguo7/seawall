"""Sending a model's answers back the way they came.

Reasoning models return more than text and tool calls: their reasoning, sealed, which they want back
with the results of the tools they called. Without it they go on, but have forgotten why they called.
Seawall has no block for these parts, so a client keeps the original answer beside the message.

An original only goes back while everything before it is what the model saw when it wrote it. Providers
refuse or ignore reasoning whose past was edited, and Seawall does edit: it shortens old tool results
and summarizes long conversations. The plain form of the message is always right, so that is the fallback.
Originals live in memory only: a resumed conversation begins without them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from seawall.engine.messages import ConversationMessage, serialize_content_block


@dataclass(frozen=True)
class Original:
    """One answer in the provider's own form."""

    source: str  # the interface and the model it came from
    seen: str  # fingerprint of all that was sent to get it
    plain: list[dict[str, Any]]  # what Seawall made of it
    items: list[dict[str, Any]]


def keep_original(message: ConversationMessage, *, source: str, seen: str, items: list[dict[str, Any]]) -> None:
    message._original = Original(source, seen, _plain(message), items)


def to_items(
    messages: list[ConversationMessage],
    *,
    source: str,
    begin: Any,
    convert: Callable[[ConversationMessage], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], str]:
    """The conversation in the provider's form, and its fingerprint for :func:`keep_original`.

    ``begin`` is what comes before the first message: the system prompt and the tools.
    """
    seen, items = _fingerprint("", begin), []
    for message in messages:
        original = message._original
        fits = original is not None and (original.source, original.seen) == (source, seen) and original.plain == _plain(message)
        part = original.items if fits else convert(message)
        items += part
        seen = _fingerprint(seen, part)
    return items, seen


def _plain(message: ConversationMessage) -> list[dict[str, Any]]:
    return [serialize_content_block(block) for block in message.content]


def _fingerprint(before: str, part: Any) -> str:
    return hashlib.sha256((before + json.dumps(part, sort_keys=True, default=str)).encode()).hexdigest()
