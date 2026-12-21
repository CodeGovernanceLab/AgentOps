"""Read Autoland's own state comment to learn whether it already blocked a head."""
from __future__ import annotations

import json
import re

STATE_RE = re.compile(r"<!-- agentops-state (\{.*?\}) -->(.*)", re.S)
# Current status lines written by Coordinator.needs_fix in bin/agentops-autoland.
BLOCKED_STATUS_RE = re.compile(r"\(Dependabot\) is blocked:|needs a fix by the author agent")


def _bot_slug(login) -> str:
    return str(login or "").removesuffix("[bot]").lower()


def _latest_state(comments, coordinator_login: str):
    """Return the match of the newest state comment written by the Coordinator bot."""
    for comment in reversed(comments or []):
        user = comment.get("user") or {}
        if user.get("type") != "Bot" or _bot_slug(user.get("login")) != _bot_slug(coordinator_login):
            continue
        match = STATE_RE.search(str(comment.get("body") or ""))
        if match:
            return match
    return None


def blocked_by_autoland(comments, head_sha: str, coordinator_login: str) -> bool:
    """True when Autoland already evaluated this exact head and reported blockers.

    Such a pull request was routed correctly: it waits for a fix or a new head, so
    dispatching Autoland again changes nothing and it is no routing alert. The
    hourly reconcile still re-evaluates it.
    """
    match = _latest_state(comments, coordinator_login) if head_sha and coordinator_login else None
    if not match or not BLOCKED_STATUS_RE.search(match.group(2)):
        return False
    try:
        blocked_head = str(json.loads(match.group(1))["history"][-1]["head"])
    except (ValueError, LookupError, TypeError):
        return False
    return len(blocked_head) >= 12 and head_sha.startswith(blocked_head)
