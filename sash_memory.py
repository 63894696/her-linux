"""Read-only SASH-style context compression for her.

This module only builds a new message list; it never mutates the input.
"""

from __future__ import annotations

import os
from typing import Any


def _text_of(msg: Any) -> str:
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(parts)
        return str(content or "")
    return str(msg or "")


def compress(
    messages,
    *,
    recent_chars: int = 600,
    anchor_chars: int = 4000,
    max_episodes: int = 15,
    anchor_keywords: tuple[str, ...] = (
        "目标", "goal", "decision", "decide", "edit", "test", "失败", "通过",
    ),
) -> list[dict]:
    """Return a compressed copy of ``messages``.

    The first system message is preserved. Recent messages are kept in full up
    to ``recent_chars``. Older decision-bearing messages are kept as episodic
    anchors. The middle is folded into one ``[folded]`` index message.
    """
    msgs = [dict(m) if isinstance(m, dict) else {"role": "user", "content": str(m)}
            for m in (messages or [])]
    if not msgs:
        return []

    system_msgs = [m for m in msgs if m.get("role") == "system"]
    body = [m for m in msgs if m.get("role") != "system"]
    if not body:
        return [dict(m) for m in msgs]

    # Recent window: keep tail messages until recent_chars.
    recent: list[dict] = []
    used = 0
    for m in reversed(body):
        text = _text_of(m)
        if recent and used + len(text) > recent_chars:
            break
        recent.insert(0, dict(m))
        used += len(text)
    if not recent:
        recent = [dict(body[-1])]

    recent_ids = {id(m) for m in recent}
    middle = [m for m in body if id(m) not in recent_ids]

    anchors: list[dict] = []
    for m in middle:
        text = _text_of(m).lower()
        if any(k.lower() in text for k in anchor_keywords):
            anchors.append(dict(m))
    anchors = anchors[-max(1, int(max_episodes or 15)):]
    # Trim anchor content to anchor_chars total, newest first.
    trimmed: list[dict] = []
    used_anchor = 0
    for m in reversed(anchors):
        text = _text_of(m)
        if used_anchor + len(text) > anchor_chars and trimmed:
            break
        trimmed.insert(0, dict(m))
        used_anchor += len(text)

    folded_count = max(0, len(middle) - len(trimmed))
    folded = None
    if folded_count:
        folded = {
            "role": "system",
            "content": f"[folded] {folded_count} 条中间消息已折叠为 SASH 索引",
        }

    result: list[dict] = []
    result.extend(dict(m) for m in system_msgs[:1])
    if folded is not None:
        result.append(folded)
    result.extend(trimmed)
    result.extend(recent)
    return result


sash_compress = compress
SashMemory = None


class SashMemoryCompressor:
    def compress(self, messages, **kwargs):
        return compress(messages, **kwargs)


SashMemory = SashMemoryCompressor
__all__ = ["compress", "sash_compress", "SashMemory", "SashMemoryCompressor"]
EOF