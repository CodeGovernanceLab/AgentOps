"""Tell the Owner when the autofix job cannot work, because its runs stay green during a pause."""
from __future__ import annotations

import datetime as dt
import re

WORKFLOW = "builder-autofix.yml"
PAUSED_RE = re.compile(r"Builder autofix paused:.*?\(([^()]+)\)")


def _pause_reason(get, repo: str, query: str) -> str | None:
    """Reason of the newest finished run in `query`: "" when it could work, None when there is no run."""
    runs = (get(f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?status=completed&per_page=1{query}") or {}).get("workflow_runs")
    if not runs:
        return None
    for job in (get(f"/repos/{repo}/actions/runs/{runs[0]['id']}/jobs") or {}).get("jobs") or []:
        for note in get(f"/repos/{repo}/check-runs/{job['id']}/annotations") or []:
            found = PAUSED_RE.search(str(note.get("message") or ""))
            if found:
                return found.group(1)
    return ""


def pause_message(get, repo: str, now: dt.datetime, *, zh: bool) -> str:
    """The message to send today, or "". A pause is reported on its first day, then every Monday."""
    reason = _pause_reason(get, repo, "")
    if not reason:
        return ""
    if now.weekday() != 0:
        yesterday = (now - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if _pause_reason(get, repo, f"&created=%3C{yesterday}"):
            return ""
    if zh:
        why = "额度用完" if reason == "quota used up" else f"AI 网关不可用（{reason}）"
        return (f"🔧 AI 自动修复已停工：{why}\n"
                "待修复的 PR 先由开发机上的 AI 处理；恢复后会自动继续，你不用操作。")
    return (f"🔧 AI autofix is paused: {reason}\n"
            "Agents on a development host fix pull requests meanwhile. It resumes by itself; no action needed.")
