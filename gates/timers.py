"""Start listed workflows on time, because GitHub starts scheduled runs hours late or not at all.

The router wakes the health check every 30 minutes. A workflow is due when its newest
run on the default branch, whatever started it, is older than its interval or than its
last planned time. So a run that GitHub did start on time is never doubled, and a missed
one is caught up.

Owner overrides list the workflows per repository, with an interval or a UTC cron line:

    "timers": {"guard.yml": {"every_minutes": 120, "inputs": {"dry_run": "false"}},
               "report.yml": {"cron": "15 21 * * 1-5"}}

GitHub still starts a daily workflow by its own schedule, hours later. List it only if a
second run is harmless, or remove that schedule.
"""

from __future__ import annotations

import datetime as dt
import re

# Wake-ups are 30 minutes apart and drift by some minutes; do not skip one for that.
SLACK = dt.timedelta(minutes=10)
# A planned time that was missed for longer than this waits for the next one.
CATCH_UP_MINUTES = 120
WORKFLOW_RE = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
CRON_ITEM_RE = re.compile(r"(?:\*|(\d+)(?:-(\d+))?)(?:/(\d+))?")
CRON_LIMITS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _cron_values(field, low, high) -> set[int]:
    values: set[int] = set()
    for item in field.split(","):
        match = CRON_ITEM_RE.fullmatch(item)
        if not match:
            raise ValueError("cron")
        first, last, step = (int(part) if part else None for part in match.groups())
        start = low if first is None else first
        end = last if last is not None else high if first is None or step else start
        if not low <= start <= end <= high or step == 0:
            raise ValueError("cron")
        values.update(range(start, end + 1, step or 1))
    return values


def parse_cron(line) -> list[set[int]] | None:
    """The allowed values of each field, or None for anything but five numeric fields."""
    fields = line.split() if isinstance(line, str) else []
    if len(fields) != len(CRON_LIMITS):
        return None
    try:
        return [_cron_values(field, *limits) for field, limits in zip(fields, CRON_LIMITS)]
    except ValueError:
        return None


def last_planned(line, now) -> dt.datetime | None:
    """The newest planned time within the catch-up window."""
    minutes, hours, days, months, weekdays = parse_cron(line)
    any_day, any_weekday = (line.split()[i].startswith("*") for i in (2, 4))
    moment = now.replace(second=0, microsecond=0)
    for _ in range(CATCH_UP_MINUTES + 1):
        day, weekday = moment.day in days, moment.isoweekday() in weekdays or moment.isoweekday() % 7 in weekdays
        # As in cron: with both a day and a weekday given, either one is enough.
        right_day = day and weekday if any_day or any_weekday else day or weekday
        if moment.minute in minutes and moment.hour in hours and moment.month in months and right_day:
            return moment
        moment -= dt.timedelta(minutes=1)
    return None


def valid_timer(workflow, timer) -> bool:
    if not isinstance(workflow, str) or not WORKFLOW_RE.fullmatch(workflow) or not isinstance(timer, dict):
        return False
    every, inputs = timer.get("every_minutes"), timer.get("inputs", {})
    planned = parse_cron(timer["cron"]) is not None if "cron" in timer else type(every) is int and 30 <= every <= 1440
    return (
        set(timer) - {"inputs"} in ({"every_minutes"}, {"cron"})
        and planned
        and isinstance(inputs, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in inputs.items())
    )


def _start_if_due(repo, workflow, timer, request, now) -> tuple[bool, str]:
    if "cron" in timer:
        due_since = last_planned(timer["cron"], now)
        if due_since is None:
            return False, ""
    else:
        due_since = now - dt.timedelta(minutes=timer["every_minutes"]) + SLACK
    base = f"/repos/{repo}/actions/workflows/{workflow}"
    state = request("GET", base).get("state")
    if state == "disabled_manually":
        return False, ""  # disabled on purpose
    if state != "active":
        return False, f"workflow {state or 'unknown'}"
    branch = request("GET", f"/repos/{repo}")["default_branch"]
    runs = request("GET", f"{base}/runs?branch={branch}&per_page=1")["workflow_runs"]
    if runs:
        newest = dt.datetime.fromisoformat(runs[0]["created_at"].replace("Z", "+00:00"))
        if newest >= due_since:
            return False, ""
    request("POST", f"{base}/dispatches", {"ref": branch, "inputs": timer.get("inputs", {})})
    return True, ""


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
            did_start, issue = _start_if_due(repo, workflow, timer, request_for(owner), now)
            started += int(did_start)
            if issue:
                problems.append(f"timer {number}: {issue}")
        except Exception as exc:
            status = getattr(exc, "code", "")
            problems.append(f"timer {number}: {type(exc).__name__} {status}".rstrip())
    return started, problems
