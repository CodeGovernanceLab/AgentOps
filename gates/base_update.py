"""Base-outdated detection and the behind-base branch updates of Autoland."""

import hashlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from gates.tier_patterns import is_funds_path_repo

GATE_OUTDATED = "Base branch advanced since this head was built; update the branch first"
# Autoland renews `agent-approved` itself, but only on the updated head.
GATE_LABEL = "Protected paths need a live owner-approved or agent-approved label"
MANUAL = "branch is behind base while owner-approved; update branch manually to avoid silently invalidating approval"


def only_base_outdated(pr, pol, statuses, reasons=(), *, dependabot=False):
    """Check trusted governance statuses and the private gate's dry-run reasons."""
    if dependabot or pr.get("mergeable_state") != "blocked" or pr.get("mergeable") is False:
        return False
    outdated = False
    for name, status in statuses.items():
        if status.get("state") not in ("failure", "error"):
            continue
        if name not in ("ai-review", "risk-gate") or "base-outdated" not in (status.get("description") or ""):
            return False
        outdated = True
    for reason in reasons:
        if pol["ai_review"] == "advisory" and re.match(r"^(?:advisory: )?No AI review receipt\b", reason, re.I):
            continue
        if reason == GATE_LABEL:
            continue
        if reason != GATE_OUTDATED:
            return False
        outdated = True
    return outdated


def _review_pending(pol, statuses, found, approved):
    ai = statuses.get("ai-review") or {}
    outdated = ai.get("state") == "failure" and "base-outdated" in (ai.get("description") or "")
    return (pol["ai_review"] != "advisory" and found is None and pol.get("require_review", True)
            and (approved or not outdated))


_GO = object()
# GitHub builds its test merge in the background; the next evaluation sees the new one.
PREVIEW_LAGS = object()
PREVIEW_WAIT_HOURS = 2
MAX_REFRESHES = 3
COMPARE_FILE_LIMIT = 300  # GitHub lists no more files for one comparison
ENTRY_FILE_RE = re.compile(r"(?<![^/])main\.py$")
REFRESH_WAIT_MINUTES = 30


def _gatekeep(coord, gh, repo, n, labels, cid, st, pol, statuses, found, approved, needs_human, sha):
    """Return _GO to continue; any other value (including None) is the caller's result."""
    if not approved and needs_human:
        return coord.say(repo, n, "needs human (behind base; skipped automatic branch update)")
    if found:
        return None  # Let the caller handle blocking review findings.
    if _review_pending(pol, statuses, found, approved):
        return coord.waiting(gh, repo, n, labels, cid, st, pol, "AI review evidence for this head")
    if st.get("update_branch_head") == sha:
        if st["update_branch_status"] >= 300:
            return coord.say(repo, n, "needs human (automatic branch update refused)")
        return "wait"
    return _GO


def _can_carry(coord, gh, repo, n, pr, labels, st, pol, statuses, sha):
    if (st.get("owner_approved_carry") or {}).get("approved_sha") == sha:
        return False
    return (coord.can_carry_owner_approval(statuses)
            and coord.is_owner_approved(gh, repo, n, sha, labels, statuses, st=st, pr=pr))


def _untouched_by_base(gh, repo, n, pr, base, sha):
    """True when the base branch changed none of the pull request's files since they parted.

    Then a merge cannot alter the pull request's own diff, and no preview is needed. The
    merged head is still compared with the approved one before the approval counts.
    """
    theirs = (gh.get(f"/repos/{repo}/compare/{sha}...{base}") or {}).get("files")
    mine = gh.pages(f"/repos/{repo}/pulls/{n}/files")
    if not isinstance(theirs, list) or len(theirs) >= COMPARE_FILE_LIMIT or not mine or len(mine) != pr.get("changed_files"):
        return False
    names = [{p for f in files for p in (f.get("filename"), f.get("previous_filename")) if p} for files in (theirs, mine)]
    return not names[0] & names[1]


def _carry_patch_id(coord, gh, repo, n, pr, sha):
    """Require proof that the update preserves the approved diff: GitHub's test merge, or untouched files.

    Returns (base tip, patch id), PREVIEW_LAGS, or None when the approval cannot carry.
    """
    # `pr["base"]["sha"]` stays at the base of the last push to the pull request, so after
    # a sibling merged it is old. The branch itself names the base that update-branch uses.
    ref = quote(pr["base"]["ref"], safe="/")
    live = gh.get(f"/repos/{repo}/git/ref/heads/{ref}") or {}
    base = (live.get("object") or {}).get("sha") or ""
    preview = pr.get("merge_commit_sha") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", base) or pr.get("mergeable") is False:
        return None
    # The open PR's test merge has the opposite parent order to update-branch.
    commit = (gh.get(f"/repos/{repo}/git/commits/{preview}") or {}) if re.fullmatch(r"[0-9a-f]{40}", preview) else {}
    if [p.get("sha") for p in commit.get("parents") or []] != [base, sha]:
        # GitHub can leave an old preview for hours after the base moved.
        own = _untouched_by_base(gh, repo, n, pr, base, sha) and coord.pr_patch_id(gh, repo, base, sha)
        return (base, own) if own else PREVIEW_LAGS
    # Comparing base...head alone uses the old merge base and misses changes
    # to hunk context that will appear in the updated branch's own diff.
    approved = coord.pr_patch_id(gh, repo, base, sha)
    if not approved or approved != coord.pr_patch_id(gh, repo, base, preview):
        return None
    return base, approved


def _await_preview(coord, gh, repo, n, cid, st, sha):
    """Record the first lagging evaluation of this head; False once the wait is over."""
    now = datetime.now(timezone.utc)
    wait = st.get("preview_wait") or {}
    if wait.get("head") != sha:
        st["preview_wait"] = {"head": sha, "since": now.isoformat()}
        coord.save_state(gh, repo, n, cid, st, "waiting: GitHub to rebuild the merge preview")
        return True
    return now - datetime.fromisoformat(wait["since"]) < timedelta(hours=PREVIEW_WAIT_HOURS)


def _record_update(coord, gh, repo, n, cid, st, pr, sha, carry):
    if not carry:
        coord.save_state(gh, repo, n, cid, st, f"updated branch `{sha[:7]}` with base")
        return coord.say(repo, n, "updated branch with base")
    st["owner_approved_carry"] = {
        "approved_sha": sha, "base_ref": pr["base"]["ref"], "base_sha": carry[0],
        "patch_id": carry[1],
    }
    coord.save_state(gh, repo, n, cid, st,
                     f"updated owner-approved branch `{sha[:7]}` with base (clean-merge carry-forward)")
    return coord.say(repo, n, "updated owner-approved branch with base")


def update_behind_branch(coord, gh, repo, n, pr, labels, cid, st, pol, runs, statuses, found, *,
                         approved, needs_human):
    """Update a behind-base PR once per head; carry owner approval only for a same-diff update.

    An approval that was carried before can carry again: see gates/owner_carry.py.
    """
    sha = pr["head"]["sha"]
    gate = _gatekeep(coord, gh, repo, n, labels, cid, st, pol, statuses, found, approved, needs_human, sha)
    if gate is not _GO:
        return gate
    ctx = {"pr": pr, "runs": runs, "statuses": statuses, "found": found}
    if approved and not _can_carry(coord, gh, repo, n, pr, labels, st, pol, statuses, sha):
        return coord.escalate(gh, repo, n, labels, cid, st, MANUAL, context=ctx)
    # An Owner approval that carries over the same diff replaces the supervised push proof.
    if not approved and coord._pr_touches_funds_path(gh, repo, n, pol, expected_count=pr.get("changed_files")):
        return coord._skip_funds_update_branch(gh, repo, n, pr, cid, st, sha)
    carry = _carry_patch_id(coord, gh, repo, n, pr, sha) if approved else None
    if carry is PREVIEW_LAGS:
        if _await_preview(coord, gh, repo, n, cid, st, sha):
            return "wait"
        carry = None
    if approved and not carry:
        return coord.escalate(gh, repo, n, labels, cid, st, MANUAL, context=ctx)
    status, _ = coord.act(gh, "PUT", f"/repos/{repo}/pulls/{n}/update-branch", {"expected_head_sha": sha})
    st["update_branch_head"], st["update_branch_status"] = sha, status
    if status >= 300:
        reason = f"branch is behind base and GitHub refused update-branch ({status}); update branch manually"
        return coord.escalate(gh, repo, n, labels, cid, st, reason, context=ctx)
    return _record_update(coord, gh, repo, n, cid, st, pr, sha, carry)


def _may_refresh(pr, labels, st, blockers, comments):
    """True when only checks failed and nobody else is working on or deciding about the branch."""
    return (
        not {"owner-approved", "needs-human", "do-not-merge/hold"} & set(labels)
        and pr.get("mergeable") is True and st.get("update_branch_head") != pr["head"]["sha"]
        and (pr.get("user") or {}).get("login") != "dependabot[bot]"
        and all(b.startswith(("check ", "status ")) for b in blockers)
        and not any("<!-- agentops-claim " in (c.get("body") or "") for c in comments or [])
    )


def _funds_path_beyond_entry_files(coord, gh, repo, n, pr, pol):
    """Funds-path check for a refresh, without the file names that every service has.

    `main.py` counts as funds-path everywhere. In a repository that is not a funds-path
    repository and has not turned `auto_pins` off, that alone does not stop an update. The classifier
    still counts it, so a pull request updated by Autoland then asks the Owner on Telegram.
    """
    if not coord._pr_touches_funds_path(gh, repo, n, pol, expected_count=pr.get("changed_files")):
        return False
    if pol.get("auto_pins", True) is not True or is_funds_path_repo(repo, pol):
        return True
    files = gh.pages(f"/repos/{repo}/pulls/{n}/files") or []
    if len(files) != pr.get("changed_files"):
        return True
    # Only the name is neutral: the folder it is in still counts.
    renamed = [{**f, **{key: ENTRY_FILE_RE.sub("service.py", f[key])
                        for key in ("filename", "previous_filename") if f.get(key)}} for f in files]
    return coord._files_touch_funds_path(renamed, pol)


def _refresh_before_fix(coord, gh, repo, n, pr, labels, cid, st, pol, blockers, comments):
    """Update a behind branch once before its failed checks go to the author agent.

    The base may already hold the cure, such as a newer scan rule, and the update repeats
    every check. Returns the caller's result, or None to ask for a fix as usual. Each set of
    failures is tried once, so checks that fail again are not hidden by another update.
    """
    sha = pr["head"]["sha"]
    last = st.get("refresh") or {}
    if last.get("head") == sha:
        # GitHub updates in the background; the old head may be evaluated again meanwhile.
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last["at"])
        return "wait" if age < timedelta(minutes=REFRESH_WAIT_MINUTES) else None
    if not _may_refresh(pr, labels, st, blockers, comments):
        return None
    names = "\n".join(sorted(b.split(":", 1)[0] for b in blockers))
    failure = hashlib.sha256(names.encode()).hexdigest()[:16]
    tried = last.get("tried") or []
    if failure in tried or len(tried) >= MAX_REFRESHES:
        return None
    diff = gh.get(f"/repos/{repo}/compare/{quote(pr['base']['ref'], safe='')}...{sha}") or {}
    if not isinstance(diff, dict) or not diff.get("behind_by"):
        return None
    if _funds_path_beyond_entry_files(coord, gh, repo, n, pr, pol):
        return None
    status, _ = coord.act(gh, "PUT", f"/repos/{repo}/pulls/{n}/update-branch", {"expected_head_sha": sha})
    if status >= 300:
        return None
    st["update_branch_head"], st["update_branch_status"] = sha, status
    st["refresh"] = {"head": sha, "at": datetime.now(timezone.utc).isoformat(), "tried": [*tried, failure]}
    coord.save_state(gh, repo, n, cid, st, f"updated branch `{sha[:7]}` with base to repeat its failed checks")
    return coord.say(repo, n, "updated branch with base before asking for a fix")


def refresh_or_fix(coord, gh, repo, n, pr, labels, cid, st, pol, blockers, comments, *, context):
    return (_refresh_before_fix(coord, gh, repo, n, pr, labels, cid, st, pol, blockers, comments)
            or coord.needs_fix(gh, repo, n, pr, labels, cid, st, pol, blockers, context=context))


def gate_base_update(coord, gh, repo, n, pr, labels, cid, st, pol, reasons, context, dependabot_login):
    """Private-gate route: update instead of needs-fix when the gate only reports an old base."""
    ctx = context or {}
    statuses = ctx.get("statuses") or {}
    bot = (pr.get("user") or {}).get("login") == dependabot_login
    if not only_base_outdated(pr, pol, statuses, reasons, dependabot=bot):
        return None
    return coord._update_behind_branch(gh, repo, n, pr, labels, cid, st, pol, ctx.get("runs") or [],
                                       statuses, ctx.get("found"))
