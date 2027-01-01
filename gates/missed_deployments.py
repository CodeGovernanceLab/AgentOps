"""Send the notice of a waiting deployment again when its first one may have been lost.

GitHub sends one "waiting" event per deployment job and never repeats it. If the router
or Telegram failed at that moment, or the event came before the approval was readable,
the Owner never gets a card. So the health check asks GitHub to deliver the event again:
once for every deployment that waits for the Owner, and up to three times while the
router answers with an error. The router only refreshes a card that already exists.

A card can also be buried under later messages. After seven hours one more event makes
the router move the card to the end of the chat (it does that from six hours on, once).

Logs of this repository are public: results are counts and HTTP codes, never names.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request

API = "https://api.github.com"
# Leave the normal card time to arrive.
MIN_AGE = dt.timedelta(minutes=10)
# GitHub keeps deliveries for three days.
MAX_AGE = dt.timedelta(days=3)
MAX_RESENDS = 3
REMIND_AFTER = dt.timedelta(hours=7)
MAX_PAGES = 300
NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def _time(text) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def app_client(jwt, opener=urllib.request.urlopen):
    """Call an App endpoint; returns the answer and the address of the next page."""
    def call(method, path):
        request = urllib.request.Request(path if path.startswith(API + "/") else API + path, method=method, headers={
            "Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
            "User-Agent": "agentops-health/1.0", "X-GitHub-Api-Version": "2022-11-28",
        })
        with opener(request, timeout=30) as response:
            raw = response.read()
            following = NEXT_RE.search(response.headers.get("Link") or "")
            return json.loads(raw) if raw else {}, following.group(1) if following else None
    return call


def _repositories(request):
    page = 1
    while True:
        found = request("GET", f"/installation/repositories?per_page=100&page={page}")["repositories"]
        yield from (repo for repo in found if not repo.get("archived"))
        if len(found) < 100:
            return
        page += 1


def _waits_for(pending, login) -> bool:
    return any(
        (reviewer.get("reviewer") or {}).get("login", "").lower() == login.lower()
        for entry in pending for reviewer in entry.get("reviewers") or []
    )


def waiting_runs(request, login, now) -> dict[int, dict]:
    """Runs of one installation that wait for the Owner, by run id."""
    runs = {}
    for repo in _repositories(request):
        base = f"/repos/{repo['full_name']}/actions/runs"
        for run in request("GET", f"{base}?status=waiting&per_page=100")["workflow_runs"]:
            # A rerun keeps created_at, its events start at run_started_at.
            started = _time(run.get("run_started_at") or run["created_at"])
            if MIN_AGE <= now - started <= MAX_AGE and _waits_for(
                    request("GET", f"{base}/{run['id']}/pending_deployments"), login):
                runs[run["id"]] = {"repository_id": repo["id"], "started": started}
    return runs


def find_notices(app, runs) -> dict[int, list[dict]]:
    """The "waiting" deliveries of each run, newest first."""
    notices: dict[int, list[dict]] = {run_id: [] for run_id in runs}
    repositories = {run["repository_id"] for run in runs.values()}
    oldest = min(run["started"] for run in runs.values())
    path = "/app/hook/deliveries?per_page=100"
    for _ in range(MAX_PAGES):
        page, path = app("GET", path)
        for item in page:
            if (item["event"], item.get("action")) != ("workflow_job", "waiting") or item.get("repository_id") not in repositories:
                continue
            detail, _next = app("GET", f"/app/hook/deliveries/{item['id']}")
            run_id = detail["request"]["payload"]["workflow_job"]["run_id"]
            if run_id in runs and _time(item["delivered_at"]) >= runs[run_id]["started"]:
                notices[run_id].append(item)
        if not path or not page or _time(page[-1]["delivered_at"]) < oldest:
            return notices
    raise RuntimeError("too many deliveries")


def _answered(notice) -> bool:
    return 200 <= (notice.get("status_code") or 0) < 300


def _next_step(notices, started, now) -> str:
    """"send", "done" or "failed" for one waiting deployment."""
    due = started + REMIND_AFTER
    if now >= due:
        later = [notice for notice in notices if _time(notice["delivered_at"]) >= due]
        if not later:
            return "send"
        resends = len(later)
    else:
        resends = sum(bool(notice.get("redelivery")) for notice in notices)
    if resends and _answered(notices[0]):
        return "done"
    return "failed" if resends >= MAX_RESENDS else "send"


def resend_missed(owners, login, request_for, app, now=None) -> tuple[str, int]:
    """Returns a line for the public log and the number of deployments still without an answer."""
    now = now or dt.datetime.now(dt.timezone.utc)
    runs: dict[int, dict] = {}
    for owner in owners:
        runs.update(waiting_runs(request_for(owner), login, now))
    if not runs:
        return "Deployments waiting for the Owner: 0", 0
    codes, resent, failed = [], 0, 0
    for run_id, notices in find_notices(app, runs).items():
        codes.append(str(notices[0].get("status_code")) if notices else "none")
        step = _next_step(notices, runs[run_id]["started"], now) if notices else "done"
        if step == "send":
            app("POST", f"/app/hook/deliveries/{notices[0]['id']}/attempts")
        resent += step == "send"
        failed += step == "failed"
    line = (f"Deployments waiting for the Owner: {len(runs)} (last answer to the notice: {', '.join(codes)}), "
            f"notices sent again: {resent}, without an answer: {failed}")
    return line, failed
