"""Limits on unattended merging. They hold a merge back; they never approve one.

1. Stop switch: the Owner stops every merge in every repository with one tap. The state
   lives in the webhook router, where only the Owner's tap changes it.
2. Red default branch: once a required check fails there, only a change that already
   contains the newest commit may merge. The merge that broke it is reverted by a pull
   request, which passes the normal checks and tiers.
3. New dependency versions wait some days, because a bad release is usually found and
   withdrawn within that time.

A hold waits quietly and ends by itself, so it never becomes a question to the Owner.
"""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

from gates.router_client import router_url, signed_post

DEPENDABOT = "dependabot[bot]"
MIN_AGE_KEY, MIN_AGE_DAYS = "dependabot_min_age_days", 3
REVERT_PREFIX = "revert-"  # GitHub names the branch of its own revert pull requests like this.
# These run on pull requests only, so they say nothing about the default branch.
PULL_REQUEST_ONLY = frozenset({"ai-review", "pr-template", "risk-gate", "clearing-label"})
BROKEN = frozenset({"failure", "timed_out", "startup_failure", "error"})
FINE = frozenset({"success", "neutral", "skipped"})
LOOK_BACK_COMMITS, LOOK_BACK_HOURS = 5, 24
AGENT = "agentops-autoland/1.0"
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_VERSION_RE = re.compile(r"""^\s*-\s+dependency-name:\s*["']?([^\s"']+)["']?\s*\n\s+dependency-version:\s*["']?([^\s"']+)""", re.M)
_REVERT = ("mutation($id: ID!, $body: String!) { revertPullRequest(input: {pullRequestId: $id, body: $body}) "
           "{ revertPullRequest { number } } }")


def _hold(coord, gh, repo, n, cid, st, sha, reason) -> str:
    if st.get("held") != [sha, reason]:
        st["held"] = [sha, reason]
        for key in ("waiting_head", "waiting_since"):
            st.pop(key, None)
        coord.save_state(gh, repo, n, cid, st, f"on hold: {reason}")
    coord.say(repo, n, f"on hold: {reason}")
    return "wait"


# ---- new versions ---------------------------------------------------------
def _proposed(coord, commits: list[dict], opened: str) -> dict[str, str]:
    """Each proposed version of a third party, with the date Dependabot proposed it."""
    for commit in commits:
        data = commit.get("commit") or {}
        if (commit.get("author") or {}).get("login") == DEPENDABOT and (data.get("verification") or {}).get("verified"):
            message, date = str(data.get("message") or ""), (data.get("committer") or {}).get("date") or opened
            versions = _VERSION_RE.findall(message)
            if versions:
                return {f"{name}@{version}": date for name, version in versions if not coord.owned(name)}
            # Without versions in the message, any other message counts as another proposal.
            return {hashlib.sha256(message.encode()).hexdigest()[:16]: date}
    return {"unknown": opened}


def hold_new_version(coord, gh, repo, n, pr, labels, statuses, cid, st, pol, now=None) -> str | None:
    """Hold a Dependabot update until its versions are old enough, unless the Owner approved it."""
    days = pol.get(MIN_AGE_KEY, MIN_AGE_DAYS)
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
        days = MIN_AGE_DAYS
    before = st.get("versions_seen") or {}
    # A rebase gives the commit a new date, so the first date of the same version counts.
    seen = {version: min(date, before.get(version, date))
            for version, date in _proposed(coord, gh.pages(f"/repos/{repo}/pulls/{n}/commits"), pr["created_at"]).items()}
    st["versions_seen"] = seen
    if not seen:
        return None
    ready = datetime.strptime(max(seen.values()), _TIME).replace(tzinfo=timezone.utc) + timedelta(days=days)
    sha = pr["head"]["sha"]
    if (now or datetime.now(timezone.utc)) >= ready or coord.is_owner_approved(gh, repo, n, sha, labels, statuses, st=st, pr=pr):
        return None
    return _hold(coord, gh, repo, n, cid, st, sha, f"new version, merges from {ready.strftime(_TIME)}")


# ---- red default branch ---------------------------------------------------
def _results(coord, gh, repo: str, sha: str, required: list[str]) -> dict[str, tuple[str, dict | None]]:
    """Finished result of each required check on one commit: (conclusion, check run or None)."""
    runs, statuses = coord.checks(gh, repo, sha)
    state = coord.evaluate_ci_state(runs, statuses, required)
    names = set(state["required_non_gate"]) - PULL_REQUEST_ONLY
    found = {name: (str(statuses[name].get("state")), None) for name in names if name in statuses}
    found.update({r["name"]: (str(r.get("conclusion")), r) for r in state["latest_runs"] if r.get("name") in names})
    return found


def broken_checks(coord, gh, repo: str, branch: str, pol: dict) -> tuple[str, dict[str, dict]]:
    """Newest commit of the branch, and the required checks whose newest result there is a failure.

    Each check has `run` (its newest failed run), `since` (the oldest commit of this failure) and
    `known` (False when no earlier success was found, so the cause is unclear).
    """
    required = coord.required_checks(gh, repo, branch, pol)
    names = {name for name in required if name not in PULL_REQUEST_ONLY}
    query = urllib.parse.urlencode({"sha": branch, "per_page": LOOK_BACK_COMMITS})
    commits = (gh.get(f"/repos/{repo}/commits?{query}") or []) if names else []
    broken, passed = {}, set()
    for commit in commits:
        for name, (result, run) in _results(coord, gh, repo, commit["sha"], required).items():
            if name in passed:
                continue
            if result in FINE:
                passed.add(name)
            elif result in BROKEN:
                broken.setdefault(name, {"run": run})["since"] = commit["sha"]
        if names <= passed:
            break
    return (commits[0]["sha"] if commits else ""), {name: {**b, "known": name in passed} for name, b in broken.items()}


def _red_branch_reason(coord, gh, repo: str, pr: dict, pol: dict) -> str:
    tip, broken = broken_checks(coord, gh, repo, pr["base"]["ref"], pol)
    if not broken:
        return ""
    # A repair or a revert starts from the newest commit, and its own checks show that it helps.
    compared = gh.get(f"/repos/{repo}/compare/{tip}...{pr['head']['sha']}") or {}
    if compared.get("behind_by") == 0:
        return ""
    return f"the default branch fails {', '.join(sorted(broken))}; only a change based on its newest commit may merge"


# ---- stop switch ----------------------------------------------------------
def _stop_reason(coord) -> str:
    """Ask right before a merge. No interactive bot means no switch; an unclear answer means stop."""
    if not coord.telegram_token or not coord.telegram_chat_id:
        return ""
    try:
        endpoint = router_url(coord.telegram_token, "/merge-switch", AGENT)
        if endpoint == "":
            return ""
        answer = endpoint and signed_post(coord.telegram_token, endpoint, "agentops-merge-switch",
                                          {"chat": coord.telegram_chat_id}, AGENT, timeout=15)
        if answer and answer.get("paused") in (True, False):
            return "the Owner stopped automatic merging" if answer["paused"] else ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        coord.out(f"warning: stop switch not read ({type(err).__name__} {getattr(err, 'code', '')})")
    coord.switch_unread = True
    return "the stop switch cannot be read"


def hold_merge(coord, gh, repo, n, pr, cid, st, pol) -> str | None:
    """The last question before every merge, also for one the Owner approved."""
    reason = _red_branch_reason(coord, gh, repo, pr, pol) or _stop_reason(coord)
    if reason:
        return _hold(coord, gh, repo, n, cid, st, pr["head"]["sha"], reason)
    st.pop("held", None)
    return None


# ---- revert ---------------------------------------------------------------
def _rerun_once(coord, repo: str, broken: dict[str, dict]) -> bool:
    """Give a failed job one more run, so that a network fault does not cause a revert."""
    ci = coord.api(repo.split("/")[0], "ci")
    runs = [b["run"] for b in broken.values() if b["run"] and (b["run"].get("app") or {}).get("slug") == "github-actions"]
    if ci is None or not runs:
        return False
    first = [r for r in runs if (ci.get(f"/repos/{repo}/actions/jobs/{r['id']}") or {}).get("run_attempt") == 1]
    return bool(first) and coord._rerun_actions_jobs(ci, repo, first)


def _merged_by_autoland(coord, gh, repo: str, sha: str) -> dict | None:
    """The pull request Autoland merged as this commit. A revert is never reverted again."""
    for item in gh.get(f"/repos/{repo}/commits/{sha}/pulls") or []:
        if item.get("merged_at") and item.get("merge_commit_sha") == sha:
            pull = gh.get(f"/repos/{repo}/pulls/{item['number']}") or {}
            by, ref = pull.get("merged_by") or {}, str((pull.get("head") or {}).get("ref") or "")
            if by.get("type") == "Bot" and by.get("login") == f"{coord.coordinator}[bot]" and not ref.startswith(REVERT_PREFIX):
                return pull
    return None


def revert_body(number: int, checks: list[str]) -> str:
    names = ", ".join(f"`{name}`" for name in checks)
    return "\n".join([
        "## AI assistance", "- Model / agent: AgentOps Autoland (unattended, no model involved)", "",
        "## What changed", f"- Reverts #{number}.", "",
        "## How verified", f"- {names} passed on the default branch before #{number} was merged and failed after it, "
        "also when run again. The checks on this pull request are the evidence that the revert helps.", "",
        "## Why", "- Automatic merging is on hold in this repository until its default branch passes again.", "",
        "## Risk", f"- Takes back the change of #{number}. Close this pull request if a repair is merged instead.", "",
        "## Owner Decision", "- None expected, unless the change itself is of a kind that the Owner decides.", "",
    ])


def _failed_revert_text(repo: str, number: int, zh: bool) -> str:
    link = f"https://github.com/{repo}/pull/{number}"
    if zh:
        return (f"⚠️ {repo.split('/')[1]} 主分支检查失败\n#{number} 合并后出错，自动撤销没有成功。"
                f"这个仓库先暂停自动合并。\n下一步：让 AI 会话修复\n{link}")
    return (f"⚠️ {repo.split('/')[1]}: checks fail on the default branch\n#{number} broke them and could not be reverted "
            f"automatically. Automatic merging is on hold in this repository.\nNext step: have an AI session repair it\n{link}")


def _revert(coord, gh, repo: str, pull: dict, checks: list[str]) -> str:
    n = pull["number"]
    cid, st = coord.state(gh, repo, n)
    if st.get("reverted"):
        return ""
    # Recorded first: one attempt for each merge, also when a later step fails.
    st["reverted"] = pull["merge_commit_sha"]
    coord.save_state(gh, repo, n, cid, st, f"the default branch fails {', '.join(checks)} since this merge; opening a revert")
    if coord.dry:
        return coord.say(repo, n, "would open a revert")
    _, data = coord.act(gh, "POST", "/graphql", {"query": _REVERT, "variables": {
        "id": pull["node_id"], "body": revert_body(n, checks)}})
    opened = (((data or {}).get("data") or {}).get("revertPullRequest") or {}).get("revertPullRequest") or {}
    if opened.get("number"):
        return coord.say(repo, n, f"opened revert #{opened['number']}")
    coord.notify(_failed_revert_text(repo, n, coord.telegram_locale.startswith("zh")))
    return coord.say(repo, n, "revert failed; the Owner was told")


def repair_branch(coord, gh, repo: str) -> str:
    """Revert the merge that broke the default branch, when it is clear which one it was."""
    branch = (gh.get(f"/repos/{repo}") or {}).get("default_branch")
    pol = coord.policy(gh, repo, branch) if branch else {}
    if not pol.get("enabled"):
        return ""
    _, broken = broken_checks(coord, gh, repo, branch, pol)
    known = {name: b for name, b in broken.items() if b["known"]}
    if not known:
        return ""
    if _rerun_once(coord, repo, known):
        return f"{repo}: running the failed checks of the default branch again"
    since = known[min(known)]["since"]
    pull = _merged_by_autoland(coord, gh, repo, since)
    return _revert(coord, gh, repo, pull, sorted(name for name, b in known.items() if b["since"] == since)) if pull else ""


def repair_branches(coord, gh, owner: str, now: datetime | None = None) -> None:
    """Look at every repository of this owner that got a merge in the last day."""
    since = ((now or datetime.now(timezone.utc)) - timedelta(hours=LOOK_BACK_HOURS)).strftime(_TIME)
    query = urllib.parse.quote(f"is:pr is:merged archived:false user:{owner} merged:>={since}")
    try:
        repos = {item["repository_url"].split("/repos/")[1] for item in gh.pages(f"/search/issues?q={query}", "items")}
    except (RuntimeError, OSError) as err:
        coord.out(f"{owner}: merged search failed ({type(err).__name__})")
        return
    for repo in sorted(repos):
        try:
            repair_branch(coord, gh, repo)
        except (RuntimeError, OSError, TypeError, ValueError, KeyError, AttributeError) as err:
            coord.out(f"{repo}: default branch not checked ({type(err).__name__})")
