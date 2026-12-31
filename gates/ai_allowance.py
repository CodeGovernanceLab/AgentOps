"""Warn once before an AI caller reaches its monthly limit in the central gateway.

At the limit the gateway refuses the caller until the next month. The gateway is reached
only through its address and a short-lived sign-in, so it may run in any account.

What was already sent is kept in one issue. It may be public, so it holds only keyed digests.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
from typing import Callable

LEVELS = (80, 95)  # percent of the month's limit; one message for each
ISSUE_TITLE = "AI allowance warnings sent this month"
STATE_AUTHOR = "github-actions[bot]"
_STATE = re.compile(r"<!-- ai-allowance (\{.*?\}) -->", re.S)


def levels_reached(caller: dict) -> tuple[int, int]:
    """(whole percent used, highest level reached or 0)."""
    limit = float(caller["month_limit_usd"])
    if limit <= 0:
        return 0, 0
    percent = float(caller["month_cost_usd"]) / limit * 100
    return int(percent), max((level for level in LEVELS if percent >= level), default=0)


def message(caller: dict, percent: int, *, zh: bool) -> str:
    name = str(caller["caller"])[:60]
    amount = f"${float(caller['month_cost_usd']):.2f} / ${float(caller['month_limit_usd']):.2f}"
    if zh:
        return (f"⚠️ AI 额度快用完 · {name}\n\n本月已用：{percent}%（{amount}）\n"
                "用完后：它的 AI 功能会停到下月 1 号（UTC）\n下一步：查用量为什么高，再决定减少调用还是提高上限")
    return (f"⚠️ AI allowance nearly used · {name}\n\nUsed this month: {percent}% ({amount})\n"
            "At the limit: its AI calls stop until the 1st of next month (UTC)\n"
            "Next step: find out why it is high, then use less or raise the limit")


class SentWarnings:
    """The issue that remembers which warnings went out this month."""

    def __init__(self, request: Callable, repo: str, month: str):
        self.request, self.repo, self.month = request, repo, month
        query = f"/repos/{repo}/issues?state=open&creator={STATE_AUTHOR.replace('[', '%5B').replace(']', '%5D')}&per_page=100"
        # Anybody may open an issue with this title; only our own one counts.
        issue = next((i for i in request("GET", query) if i.get("title") == ISSUE_TITLE
                      and (i.get("user") or {}).get("login") == STATE_AUTHOR), None)
        self.number = issue and issue["number"]
        found = _STATE.search((issue or {}).get("body") or "")
        state = json.loads(found.group(1)) if found else {}
        self.sent: dict[str, int] = state["sent"] if state.get("month") == month else {}

    def save(self) -> None:
        state = json.dumps({"month": self.month, "sent": self.sent}, sort_keys=True)
        body = f"Written by `bin/agentops-ai-allowance`, so that no warning is sent twice.\n\n<!-- ai-allowance {state} -->"
        if self.number:
            self.request("PATCH", f"/repos/{self.repo}/issues/{self.number}", {"body": body})
        else:
            created = self.request("POST", f"/repos/{self.repo}/issues", {"title": ISSUE_TITLE, "body": body})
            self.number = created["number"]


def run(usage: dict, store: SentWarnings, send: Callable[[str], bool], *, key: str, zh: bool) -> tuple[int, int]:
    """(sent, failed). Raises when the answer has no monthly numbers, so a silent gap is impossible."""
    sent = failed = 0
    for caller in usage["callers"]:
        percent, level = levels_reached(caller)
        digest = hmac.new(key.encode(), str(caller["caller"]).encode(), hashlib.sha256).hexdigest()[:16]
        if level <= store.sent.get(digest, 0):
            continue
        if not send(message(caller, percent, zh=zh)):
            failed += 1
            continue
        store.sent[digest] = level
        store.save()  # at once, so that a later failure cannot repeat this message
        sent += 1
    return sent, failed


def month_of(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m")
