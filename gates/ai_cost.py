"""AI cost of the past week, read from the central gateway for the weekly Telegram report."""
from __future__ import annotations

import json
import os
import urllib.request

SHOWN_CALLERS = 3


def read_week(env=os.environ, opener=urllib.request.urlopen) -> dict | None:
    """The answer of `GET /v1/usage`, or None when it cannot be read. Never raises."""
    base = str(env.get("AI_GATEWAY_URL") or "").strip().rstrip("/")
    token = str(env.get("AI_GATEWAY_TOKEN") or "").strip()
    if not base.startswith("https://") or not token:
        return None
    request = urllib.request.Request(
        base + "/v1/usage",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "agentops-weekly-report/1.0"},
    )
    try:
        with opener(request, timeout=30) as response:
            usage = json.loads(response.read())
        float(usage["total_usd"]), float(usage["previous_total_usd"])
        return usage if isinstance(usage["callers"], list) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cost_lines(usage: dict | None, *, zh: bool) -> list[str]:
    """Two short lines for Telegram: the total, and who caused most of it."""
    if usage is None:
        return ["AI 费用：这次没有读到" if zh else "AI cost: could not be read"]
    total, before = float(usage["total_usd"]), float(usage["previous_total_usd"])
    lines = [
        f"AI 费用：${total:.2f}（前一周 ${before:.2f}）" if zh
        else f"AI cost: ${total:.2f} (week before ${before:.2f})"
    ]
    callers = sorted(
        ((float(c.get("cost_usd") or 0), str(c.get("caller") or "?")) for c in usage["callers"]),
        key=lambda item: (-item[0], item[1]),
    )
    top = [f"{name} ${cost:.2f}" for cost, name in callers[:SHOWN_CALLERS] if cost >= 0.005]
    if top:
        lines.append(("最多：" if zh else "Most: ") + ("、" if zh else ", ").join(top))
    return lines
