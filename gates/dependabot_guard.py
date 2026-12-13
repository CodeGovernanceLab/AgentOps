"""Detect Dependabot rebase rejections so Autoland does not stall for 72 hours."""
from __future__ import annotations

import re
from typing import Any

DEPENDABOT_LOGIN = "dependabot[bot]"
_REJECT_RE = re.compile(
    r"only users with push access can use that command|"
    r"can(?:'t|not) rebase|unable to rebase|won(?:'t| not) rebase",
    re.I,
)


def find_dependabot_rebase_rejection(comments: list[dict[str, Any]], *, since: str = "") -> str:
    """Return a concise reason if dependabot[bot] rejected a rebase command after ``since``."""
    for comment in reversed(comments):
        login = ((comment.get("user") or {}).get("login") or "").lower()
        if login != DEPENDABOT_LOGIN:
            continue
        created = str(comment.get("created_at") or "")
        if since and created and created < since:
            continue
        body = str(comment.get("body") or "")
        match = _REJECT_RE.search(body)
        if match:
            return f"Dependabot rejected rebase command ({match.group(0)})"
    return ""
