"""Google Cloud cost of this month against the same days of the month before, for the weekly report.

Read from the standard billing export in BigQuery. Silent while the increase is small.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import urllib.request

MIN_PERCENT = 30
MIN_USD = 5
SHOWN = 3
_TABLE = re.compile(r"[a-z0-9-]+\.[A-Za-z0-9_]+\.gcp_billing_export_v1_[A-Z0-9_]+")

# Cost after credits, which is what is paid. The day is the UTC day of use.
_QUERY = """
SELECT IFNULL(project.id, '-') AS project,
  SUM(IF(DATE(usage_start_time) >= @month, paid, 0)) AS now,
  SUM(IF(DATE(usage_start_time) < @month, paid, 0)) AS before
FROM (SELECT project, usage_start_time,
        cost + IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0) AS paid
      FROM `{table}`
      WHERE DATE(usage_start_time) BETWEEN @month AND @last
         OR DATE(usage_start_time) BETWEEN @month_before AND @last_before)
GROUP BY project
"""


def periods(today: dt.date) -> dict[str, dt.date]:
    """The full days of this month, and as many of the month before. On the 1st: the two former months."""
    last = today - dt.timedelta(days=1)
    month = last.replace(day=1)
    end_before = month - dt.timedelta(days=1)
    month_before = end_before.replace(day=1)
    return {"month": month, "last": last, "month_before": month_before,
            "last_before": min(end_before, month_before + (last - month))}


def google_token() -> str:
    """Short-lived token of the workflow's Google sign-in; empty without one."""
    try:
        return subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True,
                              timeout=60, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def read_cost(today: dt.date, env=os.environ, opener=urllib.request.urlopen, sign_in=google_token) -> list[tuple[str, float, float]] | None:
    """(project, this month, before), or None when it cannot be read. Never raises."""
    table = env.get("BILLING_TABLE", "")
    token = sign_in() if _TABLE.fullmatch(table) else ""
    if not token:
        return None
    body = {
        "query": _QUERY.format(table=table), "useLegacySql": False, "timeoutMs": 60000,
        "maximumBytesBilled": "1000000000", "parameterMode": "NAMED",
        "queryParameters": [{"name": name, "parameterType": {"type": "DATE"}, "parameterValue": {"value": day.isoformat()}}
                            for name, day in periods(today).items()],
    }
    request = urllib.request.Request(
        f"https://bigquery.googleapis.com/bigquery/v2/projects/{table.split('.')[0]}/queries",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with opener(request, timeout=90) as response:
            answer = json.loads(response.read())
        if not answer["jobComplete"]:
            return None
        rows = [[cell["v"] for cell in row["f"]] for row in answer.get("rows", [])]
        return [(name, float(now or 0), float(before or 0)) for name, now, before in rows]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cloud_cost_lines(costs: list[tuple[str, float, float]] | None, *, configured: bool, zh: bool) -> list[str]:
    """Lines for Telegram; none when nothing is configured or the increase is small."""
    if not configured:
        return []
    if not costs:  # no rows at all means that the export has stopped
        return ["谷歌云费用：这次没有读到" if zh else "Google Cloud cost: could not be read"]
    now, before = sum(c[1] for c in costs), sum(c[2] for c in costs)
    if now - before <= MIN_USD or now <= before * (1 + MIN_PERCENT / 100):
        return []
    lines = [f"谷歌云费用上涨：本月到昨天 ${now:.2f}，上月同期 ${before:.2f}" if zh
             else f"Google Cloud cost is up: ${now:.2f} this month, ${before:.2f} in the same days before"]
    risen = sorted(((n - b, name) for name, n, b in costs if n - b >= 0.5), reverse=True)[:SHOWN]
    if risen:
        lines.append(("涨得最多：" if zh else "Most: ") + ("、" if zh else ", ").join(f"{name} +${up:.2f}" for up, name in risen))
    return lines
