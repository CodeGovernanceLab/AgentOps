"""Base-outdated detection and the single behind-base branch update path for Autoland."""

import re
from urllib.parse import quote

GATE_OUTDATED = "Base branch advanced since this head was built; update the branch first"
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
    return (coord.can_carry_owner_approval(repo, pol, statuses)
            and coord.is_owner_approved(gh, repo, n, sha, labels, statuses, st=st, pr=pr))


def _carry_patch_id(coord, gh, repo, pr, sha):
    """Require GitHub's test merge to preserve the approved diff before updating."""
    base = pr["base"].get("sha") or ""
    preview = pr.get("merge_commit_sha") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", preview):
        return None
    # The open PR's test merge has the opposite parent order to update-branch.
    commit = gh.get(f"/repos/{repo}/git/commits/{preview}") or {}
    if [p.get("sha") for p in commit.get("parents") or []] != [base, sha]:
        return None
    # Comparing base...head alone uses the old merge base and misses changes
    # to hunk context that will appear in the updated branch's own diff.
    approved = coord.pr_patch_id(gh, repo, base, sha)
    if not approved or approved != coord.pr_patch_id(gh, repo, base, preview):
        return None
    # The PR snapshot and preview can both lag the branch update target.
    ref = quote(pr["base"]["ref"], safe="/")
    live = gh.get(f"/repos/{repo}/git/ref/heads/{ref}") or {}
    return approved if (live.get("object") or {}).get("sha") == base else None


def _record_update(coord, gh, repo, n, cid, st, pr, sha, patch_id):
    if not patch_id:
        coord.save_state(gh, repo, n, cid, st, f"updated branch `{sha[:7]}` with base")
        return coord.say(repo, n, "updated branch with base")
    st["owner_approved_carry"] = {
        "approved_sha": sha, "base_ref": pr["base"]["ref"], "base_sha": pr["base"].get("sha") or "",
        "patch_id": patch_id,
    }
    coord.save_state(gh, repo, n, cid, st,
                     f"updated owner-approved branch `{sha[:7]}` with base (clean-merge carry-forward)")
    return coord.say(repo, n, "updated owner-approved branch with base")


def update_behind_branch(coord, gh, repo, n, pr, labels, cid, st, pol, runs, statuses, found, *,
                         approved, needs_human):
    """Update a behind-base PR once per head; carry owner approval only for a same-diff update."""
    sha = pr["head"]["sha"]
    gate = _gatekeep(coord, gh, repo, n, labels, cid, st, pol, statuses, found, approved, needs_human, sha)
    if gate is not _GO:
        return gate
    ctx = {"pr": pr, "runs": runs, "statuses": statuses, "found": found}
    if approved and not _can_carry(coord, gh, repo, n, pr, labels, st, pol, statuses, sha):
        return coord.escalate(gh, repo, n, labels, cid, st, MANUAL, context=ctx)
    if coord._pr_touches_funds_path(gh, repo, n, pol, expected_count=pr.get("changed_files")):
        return coord._skip_funds_update_branch(gh, repo, n, pr, cid, st, sha)
    patch_id = _carry_patch_id(coord, gh, repo, pr, sha) if approved else ""
    if approved and not patch_id:
        return coord.escalate(gh, repo, n, labels, cid, st, MANUAL, context=ctx)
    status, _ = coord.act(gh, "PUT", f"/repos/{repo}/pulls/{n}/update-branch", {"expected_head_sha": sha})
    st["update_branch_head"], st["update_branch_status"] = sha, status
    if status >= 300:
        reason = f"branch is behind base and GitHub refused update-branch ({status}); update branch manually"
        return coord.escalate(gh, repo, n, labels, cid, st, reason, context=ctx)
    return _record_update(coord, gh, repo, n, cid, st, pr, sha, patch_id)


def gate_base_update(coord, gh, repo, n, pr, labels, cid, st, pol, reasons, context, dependabot_login):
    """Private-gate route: update instead of needs-fix when the gate only reports an old base."""
    ctx = context or {}
    statuses = ctx.get("statuses") or {}
    bot = (pr.get("user") or {}).get("login") == dependabot_login
    if not only_base_outdated(pr, pol, statuses, reasons, dependabot=bot):
        return None
    return coord._update_behind_branch(gh, repo, n, pr, labels, cid, st, pol, ctx.get("runs") or [],
                                       statuses, ctx.get("found"))
