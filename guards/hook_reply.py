"""Read a coding tool's hook payload and answer in the form that tool expects."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable

HOSTS = ("antigravity", "claude", "codex", "cursor", "gemini")


def read_payload() -> dict:
    raw = sys.stdin.read().strip()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def reply(host: str, allowed: bool, reason: str) -> int:
    """Print the verdict in the host's form and return the exit status."""
    if host in ("antigravity", "gemini"):
        print(json.dumps({"decision": "allow"} if allowed else {"decision": "deny", "reason": reason}))
        return 0
    if host == "cursor":
        denied = {"permission": "deny", "user_message": reason, "agent_message": reason}
        print(json.dumps({"permission": "allow"} if allowed else denied))
        return 0
    if allowed:
        return 0
    print(reason, file=sys.stderr)
    return 2


def run_hook(argv: list[str] | None, doc: str | None, evaluate: Callable[[dict, str], tuple[bool, str]]) -> int:
    parser = argparse.ArgumentParser(description=doc)
    parser.add_argument("--host", choices=HOSTS, required=True, help="Payload form. Does not select a model.")
    host = parser.parse_args(argv).host
    return reply(host, *evaluate(read_payload(), host))
