"""Slow checks of pull requests, for the weekly report. Silent while everything is fast."""
from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable

SLOW_CHECK_MINUTES = 5
LONG_WAIT_MINUTES = 10
NEWEST_RUNS = 60  # per repository, enough for a typical week and cheap to read
SHOWN = 3


def _minutes(start: str | None, end: str | None) -> float:
    if not start or not end:
        return 0.0
    first, last = (dt.datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start, end))
    return max(0.0, (last - first).total_seconds() / 60)


def _finished(run: dict) -> bool:
    return run.get("event") == "pull_request" and run.get("conclusion") in ("success", "failure")


def repository_speed(repo: str, runs: Iterable[dict], jobs_of: Callable[[int], list[dict]]) -> dict:
    """Checks that are slow in at least half of their runs, and the jobs that waited for a machine.

    The jobs of a run are read only when the whole run took long enough to matter.
    """
    totals: Counter = Counter()
    slow: dict[tuple, list[float]] = defaultdict(list)
    waits: list[float] = []
    for run in filter(_finished, runs):
        workflow = run.get("workflow_id")
        totals[workflow] += 1
        if _minutes(run.get("run_started_at"), run.get("updated_at")) <= SLOW_CHECK_MINUTES:
            continue
        for job in jobs_of(run["id"]):
            if job.get("conclusion") not in ("success", "failure"):
                continue
            took = _minutes(job.get("started_at"), job.get("completed_at"))
            if took > SLOW_CHECK_MINUTES:
                slow[workflow, str(job.get("name"))].append(took)
            waited = _minutes(job.get("created_at"), job.get("started_at"))
            if waited > LONG_WAIT_MINUTES:
                waits.append(waited)
    checks = [
        (sorted(times)[len(times) // 2], repo, name)
        for (workflow, name), times in slow.items()
        if len(times) * 2 >= totals[workflow]
    ]
    return {"slow": checks, "waits": [(max(waits), repo, len(waits))] if waits else []}


def speed_lines(results: Iterable[dict], unread: int, *, zh: bool) -> list[str]:
    """Lines for Telegram; none when no limit was exceeded and every repository was read."""
    results = list(results)
    slow = sorted((item for r in results for item in r["slow"]), key=lambda x: (-x[0], x[1:]))
    waits = sorted((item for r in results for item in r["waits"]), key=lambda x: (-x[0], x[1:]))
    lines = []
    if slow:
        lines.append(f"检查超过 {SLOW_CHECK_MINUTES} 分钟：{len(slow)} 项" if zh
                     else f"Checks over {SLOW_CHECK_MINUTES} minutes: {len(slow)}")
        for took, repo, name in slow[:SHOWN]:
            short = repo.split("/")[-1]
            lines.append(f"· {short}：{name}，约 {took:.0f} 分钟" if zh else f"· {short}: {name}, about {took:.0f} min")
    if waits:
        lines.append(f"排队超过 {LONG_WAIT_MINUTES} 分钟：" if zh else f"Waited over {LONG_WAIT_MINUTES} minutes for a machine:")
        for longest, repo, count in waits[:SHOWN]:
            short = repo.split("/")[-1]
            lines.append(f"· {short}：{count} 次，最长 {longest:.0f} 分钟" if zh
                         else f"· {short}: {count} times, longest {longest:.0f} min")
    if unread:
        lines.append(f"检查速度：{unread} 个仓库或组织没有读到" if zh else f"Check speed: {unread} repositories or owners could not be read")
    return lines


def read_speed(owners: Iterable[str], pages: Callable, get: Callable, now: dt.datetime) -> tuple[list[dict], int]:
    """(results, repositories that could not be read). `pages(owner, path, key)`, `get(owner, path)`."""
    since = (now - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    repos, unread = [], 0
    for owner in owners:
        try:
            repos += [(owner, repo["full_name"]) for repo in pages(owner, "/installation/repositories", "repositories")
                      if not repo.get("archived")]
        except Exception:  # a failed sign-in must not cost the Owner the rest of the report
            unread += 1

    def read(item):
        owner, repo = item
        try:
            path = f"/repos/{repo}/actions/runs?event=pull_request&status=completed&created=%3E%3D{since}&per_page={NEWEST_RUNS}"
            return repository_speed(
                repo, get(owner, path)["workflow_runs"],
                lambda run: get(owner, f"/repos/{repo}/actions/runs/{run}/jobs?per_page=100")["jobs"])
        except (OSError, ValueError, KeyError):
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(read, repos))
    return [r for r in results if r], unread + results.count(None)
