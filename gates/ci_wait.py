"""Decide whether Autoland waits for CI, goes on, or asks the Owner."""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime, timedelta, timezone

NEEDS_FIX = "agent:needs-fix"
NO_CHECKS_REASON = "no CI check runs for the files in this change; owner approval is needed to merge without CI"
# Checks normally register within seconds of a push.
NO_CHECKS_GRACE = timedelta(minutes=10)
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_WAIT_KEYS = ("ci_waiting_head", "ci_waiting_since", "ci_waiting_timed_out", "ci_waiting_reason")
GOVERNANCE_CONTEXTS = {"risk-gate", "clearing-label", "ai-review", "pr-template"}
GOVERNANCE_RUNS = {"Evaluate PR governance", "Record the head a clearing label was added to"}
APPROVAL_GATE_CONTEXTS = {"risk-gate", "clearing-label"}
APPROVAL_GATE_RUN_NAMES = {
    "evaluate pr governance",
    "record the head a clearing label was added to",
    "risk-gate",
    "pr risk gate",
    "owner-approval",
    "owner approval",
}
APPROVAL_WAIT_RE = re.compile(
    r"\b(?:needs|requires|waiting for|awaiting|missing)\s+`?owner-approved`?\b"
    r"|\bneeds\s+owner(?:\s+approval)?\b",
    re.I,
)


def _elapsed(st, sha, now):
    """Time since this head started waiting. Starts the clock for a new head."""
    if st.get("ci_waiting_head") != sha:
        for key in _WAIT_KEYS:
            st.pop(key, None)
        st["ci_waiting_head"] = sha
        st["ci_waiting_since"] = now.strftime(_TIME)
    return now - datetime.strptime(st["ci_waiting_since"], _TIME).replace(tzinfo=timezone.utc)


def _nothing_to_wait_for(ci_state, waited):
    """No check is required, none reported, and the grace period for late checks is over.

    Path filters can leave a change without any check, and then nothing will ever
    report. A missing required check is different: it always keeps the change waiting.
    """
    only_silence = ci_state["no_checks_yet"] and not ci_state["pending_items"] and not ci_state["missing_required"]
    return only_silence and waited >= NO_CHECKS_GRACE


def _keep_waiting(coord, gh, repo, n, cid, st, pol, waited, desc, *, announce, first):
    """Record the wait, and hand it to the daily digest once it takes too long."""
    detail = f" ({desc})" if desc else ""
    hours = float(pol.get("ci_wait_timeout_hours", coord.ci_wait_timeout_hours))
    if hours > 0 and waited >= timedelta(hours=hours):
        already_marked = bool(st.get("ci_waiting_timed_out"))
        st["ci_waiting_timed_out"] = True
        st["ci_waiting_reason"] = f"waiting on CI{detail}"
        if first or not already_marked:
            coord.save_state(gh, repo, n, cid, st, f"waiting on CI (>{hours:g}h; deferred to daily digest)")
        coord.say(repo, n, "waiting on CI (timed out; deferred to daily digest)")
    elif announce:
        coord.save_state(gh, repo, n, cid, st, f"waiting for checks{detail}")
    return "wait"


def wait_for_ci(coord, gh, repo, n, pr, labels, cid, st, pol, runs, statuses, ci_state, *, first, now=None):
    """Return a result to stop with, or None when the evaluation may go on."""
    if not ci_state["pending"]:
        for key in _WAIT_KEYS:
            st.pop(key, None)
        return None
    sha = pr["head"]["sha"]
    if NEEDS_FIX in labels and st.get("last_head") and st.get("last_head") != sha:
        coord.label(gh, repo, n, labels, remove=[NEEDS_FIX])
        labels.discard(NEEDS_FIX)
    new_wait = st.get("ci_waiting_head") != sha
    waited = _elapsed(st, sha, now or datetime.now(timezone.utc))

    if _nothing_to_wait_for(ci_state, waited):
        # Silence can also mean that CI is broken, so a person decides, never this code.
        if coord.is_owner_approved(gh, repo, n, sha, labels, statuses, st=st, pr=pr):
            return None
        return coord.escalate(gh, repo, n, labels, cid, st, NO_CHECKS_REASON,
                              context={"pr": pr, "runs": runs, "statuses": statuses, "found": None, "tier": "RED"})

    return _keep_waiting(coord, gh, repo, n, cid, st, pol, waited, ci_state["pending_summary"], announce=first or new_wait,
                         first=first)


def is_approval_gate_context_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return False
    return (
        low in APPROVAL_GATE_CONTEXTS
        or low in APPROVAL_GATE_RUN_NAMES
        or "risk-gate" in low
        or "owner-approv" in low
        or "owner_approv" in low
    )


def is_approval_gate_status(context: str, status: dict | None = None) -> bool:
    if is_approval_gate_context_name(context):
        return True
    desc = str((status or {}).get("description") or "")
    return bool(APPROVAL_WAIT_RE.search(desc))


def is_approval_gate_run(run: dict) -> bool:
    name = str((run or {}).get("name") or "")
    if is_approval_gate_context_name(name):
        return True
    out = (run or {}).get("output") or {}
    text = f"{out.get('title') or ''} {out.get('summary') or ''}"
    return bool(APPROVAL_WAIT_RE.search(text))


def _latest_check_runs(runs: list[dict]) -> list[dict]:
    """Keep the newest check run per name (so passing reruns supersede earlier failures)."""
    latest: dict[str, tuple[int, int, dict]] = {}
    unnamed: list[dict] = []
    for idx, r in enumerate(runs or []):
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()
        if not name:
            unnamed.append(r)
            continue
        rid = r.get("id")
        sort_id = int(rid) if isinstance(rid, int) else -1
        prev = latest.get(name)
        if prev is None or (sort_id, idx) >= (prev[0], prev[1]):
            latest[name] = (sort_id, idx, r)
    return [item[2] for item in latest.values()] + unnamed


def _contexts(entries):
    for item in entries or []:
        if isinstance(item, dict) and item.get("context"):
            yield str(item["context"])


def _rule_contexts(rules):
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
            yield from _contexts((rule.get("parameters") or {}).get("required_status_checks"))


def branch_checks(gh, repo, branch):
    """Try rulesets first. Keep partial results if a later rule is malformed."""
    if not branch:
        return []
    ref = urllib.parse.quote(branch, safe="")
    found = []
    try:
        status, rules = gh.call("GET", f"/repos/{repo}/rules/branches/{ref}")
        if status == 200 and isinstance(rules, list):
            found.extend(_rule_contexts(rules))
    except Exception:
        pass
    if not found:
        try:
            status, data = gh.call("GET", f"/repos/{repo}/branches/{ref}/protection/required_status_checks")
            if status == 200 and isinstance(data, dict):
                found.extend(c.strip() for c in data.get("contexts") or [] if isinstance(c, str) and c.strip())
                found.extend(_contexts(data.get("checks")))
        except Exception:
            pass
    return found


def _pending_checks(latest, statuses):
    pending = []
    for run in latest:
        if run.get("status") != "completed":
            out = run.get("output") or {}
            if not APPROVAL_WAIT_RE.search(f"{out.get('title') or ''} {out.get('summary') or ''}"):
                pending.append(str(run.get("name") or "check"))
    for name, status in statuses.items():
        if status.get("state") == "pending" and not is_approval_gate_status(name, status) and name not in pending:
            pending.append(name)
    return pending


def _ci_requirements(contexts, runs, statuses):
    """Exclude approval gates, keeping required checks in policy/discovery order."""
    required = []
    for name in contexts:
        if is_approval_gate_context_name(name):
            continue
        if name in statuses and is_approval_gate_status(name, statuses[name]):
            continue
        if name in runs and is_approval_gate_run(runs[name]):
            continue
        required.append(name)
    return required


def _missing_checks(required, runs, statuses, pending):
    missing = []
    for name in required:
        status, run = statuses.get(name), runs.get(name)
        if status is None and run is None:
            missing.append(name)
        elif ((status is not None and status.get("state") == "pending")
              or (run is not None and run.get("status") != "completed")) and name not in pending:
            pending.append(name)
    return missing


def check_progress(latest, statuses, contexts):
    by_name = {str(r["name"]): r for r in latest if r.get("name")}
    pending = _pending_checks(latest, statuses)
    required = _ci_requirements(contexts, by_name, statuses)
    missing = _missing_checks(required, by_name, statuses, pending)
    # Silence is not a pass, even if the branch has no required checks.
    runs = [r for r in latest if not is_approval_gate_run(r)]
    checks = [c for c, s in statuses.items() if c not in GOVERNANCE_CONTEXTS and not is_approval_gate_status(c, s)]
    return pending, required, missing, not required and not runs and not checks
