"""Sanitize AI-generated independent diff briefs for owner decision cards."""

from __future__ import annotations

import re

_THINK_CLOSED_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_OPEN_RE = re.compile(r"<think>.*\Z", re.IGNORECASE | re.DOTALL)
_LEADING_GARBAGE_RE = re.compile(r"^[。，,.;；:：\-–—•\s]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def sanitize_independent_brief(raw_text: str, *, zh: bool, max_len: int = 360) -> str:
    """Strip leaked thinking tags, broken prefixes, and non-Chinese garbage in zh mode."""
    text = _THINK_CLOSED_RE.sub(" ", str(raw_text or ""))
    text = _THINK_OPEN_RE.sub(" ", text)
    cleaned = _LEADING_GARBAGE_RE.sub("", re.sub(r"\s+", " ", text)).strip()
    if not cleaned:
        return ""
    if zh and not _CJK_RE.search(cleaned):
        return ""
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned
