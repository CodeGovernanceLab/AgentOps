"""Redaction for text that came from GitHub or from a model.

Everything this process puts in a log line, an incident record or a GitHub
issue passes through here. The patterns lived in the incident store, so the
read-only evidence collector had to import the incident store to quote an error
message; they live on their own now because a new leak class is one edit here
and every consumer is covered, whether or not it knows what an incident is.
"""

from __future__ import annotations

import re


_SECRET_PATTERNS = (
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"""(?ix)\b(?:token|secret|password|api[_-]?key)\b["']?\s*[:=]\s*["']?[^\s,;}"']+"""),
    re.compile(r"(?i)\b(?:token|secret|password|api[_-]?key)\s+[^\s,;]+"),
    re.compile(
        r"-----BEGIN [^-]*(?:PRIVATE KEY|CERTIFICATE)-----.*?"
        r"-----END [^-]*(?:PRIVATE KEY|CERTIFICATE)-----",
        re.DOTALL,
    ),
)


def redact_text(value: object, *, maximum: int = 2000) -> str:
    text = str(value or "")
    text = "".join(character for character in text if character in "\n\t" or ord(character) >= 32)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    if len(text) > maximum:
        text = text[: maximum - 1] + "…"
    return text


def markdown_text(value: object, *, maximum: int = 1000) -> str:
    """Render untrusted text without mentions, HTML, or fenced blocks."""

    text = redact_text(value, maximum=maximum)
    text = text.replace("@", "@\u200b").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("`", "'").strip()
