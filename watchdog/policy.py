"""Admission rules: what a configured target is, and what a candidate run is.

The refusal reasons returned here are emitted verbatim as `reason` fields, so
they are the public vocabulary of the controller. They used to be written out
three times — twice in the watchdog and once in auto-recovery — which meant a
new gate had to be added twice with the same spelling or the log would describe
the same run shape under two names.

The one thing that genuinely differs between callers is the attempt rule:
rerun authority and repository maintenance both require the first attempt,
while diagnosis may read a later one. That difference stays at the call site;
everything around it is shared.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any


REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WORKFLOW_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")


def bounded_int(
    value: object,
    name: str,
    *,
    minimum: int,
    maximum: int,
    error: type[Exception],
) -> int:
    """Reject bools and out-of-range numbers with the caller's own error type.

    `isinstance(True, int)` is true, so a JSON `true` in a numeric field would
    otherwise be accepted as 1; each config loader used to repeat that check.
    """

    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise error(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def failure_reason(run: dict[str, Any]) -> str | None:
    """Why this run is not a completed, failed scheduled run; None when it is."""

    if run.get("event") != "schedule":
        return "not_schedule"
    if run.get("status") != "completed" or run.get("conclusion") != "failure":
        return "not_completed_failure"
    return None


def first_attempt_reason(run: dict[str, Any]) -> str | None:
    """Rerun authority needs the first attempt: a retry already consumed the one."""

    if run.get("run_attempt") != 1:
        return "not_first_attempt"
    return None


def attempt_reason(run: dict[str, Any]) -> str | None:
    """Reading a later attempt is allowed, but only a real attempt is worth reading."""

    attempt = run.get("run_attempt")
    if not isinstance(attempt, int) or attempt < 1:
        return "invalid_run_attempt"
    return None


def window_reason(age: timedelta, *, grace: timedelta, lookback: timedelta) -> str | None:
    """Place a run's age inside the grace period and the lookback window."""

    if age < timedelta(0):
        return "future_timestamp"
    if age < grace:
        return "within_grace_period"
    if age > lookback:
        return "outside_lookback"
    return None
