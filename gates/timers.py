"""Start listed workflows on time, because GitHub starts scheduled runs hours late or not at all.

The router wakes the health check every 30 minutes. A workflow is due when its newest
run on the default branch, whatever started it, is older than its interval. So a run
that GitHub did start on time is never doubled, and a missed one is caught up.

Owner overrides list the workflows per repository:

    "timers": {"guard.yml": {"every_minutes": 120, "inputs": {"dry_run": "false"}}}
"""

from __future__ import annotations

import datetime as dt
import re

# Wake-ups are 30 minutes apart and drift by some minutes; do not skip one for that.
SLACK = dt.timedelta(minutes=10)
WORKFLOW_RE = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")


def valid_timer(workflow, timer) -> bool:
    if not isinstance(workflow, str) or not WORKFLOW_RE.fullmatch(workflow) or not isinstance(timer, dict):
        return False
    every, inputs = timer.get("every_minutes"), timer.get("inputs", {})
    return (
        set(timer) <= {"every_minutes", "inputs"}
        and type(every) is int and 30 <= every <= 1440
        and isinstance(inputs, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in inputs.items())
    )


def _start_if_due(repo, workflow, timer, request, now) -> bool:
    base = f"/repos/{repo}/actions/workflows/{workflow}"
    if request("GET", base).get("state") != "active":
        return False  # disabled on purpose
    branch = request("GET", f"/repos/{repo}")["default_branch"]
    runs = request("GET", f"{base}/runs?branch={branch}&per_page=1")["workflow_runs"]
    if runs:
        newest = dt.datetime.fromisoformat(runs[0]["created_at"].replace("Z", "+00:00"))
        if now - newest < dt.timedelta(minutes=timer["every_minutes"]) - SLACK:
            return False
    request("POST", f"{base}/dispatches", {"ref": branch, "inputs": timer.get("inputs", {})})
    return True


def run_timers(overrides, owners, request_for, now=None) -> tuple[int, list[str]]:
    """Return (started, problems). Names stay out of problems: the caller's log is public."""
    now = now or dt.datetime.now(dt.timezone.utc)
    allowed = {owner.lower() for owner in owners}
    started, problems = 0, []
    entries = [
        (repo, workflow, timer)
        for repo, policy in overrides.items()
        for workflow, timer in (policy.get("timers") or {}).items()
    ]
    for number, (repo, workflow, timer) in enumerate(entries, 1):
        owner = repo.split("/")[0]
        if owner.lower() not in allowed or not valid_timer(workflow, timer):
            problems.append(f"timer {number}: invalid entry")
            continue
        try:
            started += _start_if_due(repo, workflow, timer, request_for(owner), now)
        except Exception as exc:
            status = getattr(exc, "code", "")
            problems.append(f"timer {number}: {type(exc).__name__} {status}".rstrip())
    return started, problems
