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

DEP_NAME_RE = re.compile(r"^\s*-\s+dependency-name:\s*[\"']?([^\s\"']+)[\"']?\s*$", re.I)
UPDATE_TYPE_RE = re.compile(r"^\s*update-type:\s*version-update:semver-(patch|minor|major)\s*$", re.M | re.I)


def parse_dependabot_entries(block: str) -> list[tuple[str, str | None]]:
    entries: list[list[str | None]] = []
    cur: list[str | None] | None = None
    for line in block.splitlines():
        m_dep = DEP_NAME_RE.match(line)
        if m_dep:
            cur = [m_dep.group(1).strip(), None]
            entries.append(cur)
            continue
        m_type = UPDATE_TYPE_RE.match(line)
        if m_type:
            if cur is None or cur[1] is not None:
                cur = ["", m_type.group(1).lower()]
                entries.append(cur)
            else:
                cur[1] = m_type.group(1).lower()
    return [(e[0] or "", e[1]) for e in entries]
