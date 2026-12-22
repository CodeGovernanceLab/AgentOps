"""Decide whether Autoland waits for CI, goes on, or asks the Owner."""

from datetime import datetime, timedelta, timezone

NEEDS_FIX = "agent:needs-fix"
NO_CHECKS_REASON = "no CI check runs for the files in this change; owner approval is needed to merge without CI"
# Checks normally register within seconds of a push.
NO_CHECKS_GRACE = timedelta(minutes=10)
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_WAIT_KEYS = ("ci_waiting_head", "ci_waiting_since", "ci_waiting_timed_out", "ci_waiting_reason")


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
