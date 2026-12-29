"""What happens after GitHub refused to merge a ready pull request."""
from __future__ import annotations


def _mark(pr, st) -> bool:
    """Mark the refused head; true the first time. The router offers the Owner a review only after this mark."""
    sha = pr["head"]["sha"]
    first = st.get("merge_refused_head") != sha
    st["merge_refused_head"] = sha
    return first


def gate_refused(coord, gh, repo, n, pr, labels, cid, st, pol):
    """The repository's own merge gate passed its dry run, but the merge failed."""
    first = _mark(pr, st)
    return coord.waiting(gh, repo, n, labels, cid, st, pol, "merge gate refused the merge", force_save=first)


def merge_refused(coord, gh, repo, n, pr, labels, cid, st, pol, status, data, pr_files,
                  workflow_reason, card_ctx):
    """GitHub did not merge this head."""
    sha = pr["head"]["sha"]
    first_refusal = _mark(pr, st)
    if status == 405:  # requirements not met yet (checks, labels, rules, or merge queue):
        err_msg = str((data or {}).get("message") or "") if isinstance(data, dict) else ""
        if "merge queue" in err_msg.lower() and pr.get("node_id"):
            return coord.enqueue_merge_queue(gh, repo, n, pr, labels, cid, st, pol)
        return coord.waiting(gh, repo, n, labels, cid, st, pol, "GitHub reports merge requirements not met (405)",
                            force_save=first_refusal)
    if status == 403:
        workflow_files = [
            p for p in (f.get("filename") for f in pr_files)
            if p and (p == ".github/workflows" or p.startswith(".github/workflows/"))
        ]
        if workflow_files:
            return coord.escalate(gh, repo, n, labels, cid, st, workflow_reason, workflow_files[:5], context=card_ctx)
    refusals = st.setdefault("refusals", {})
    refusals[sha] = refusals.get(sha, 0) + 1
    if refusals[sha] >= 3:
        return coord.escalate(gh, repo, n, labels, cid, st, f"GitHub refused the merge {refusals[sha]} times ({status})", context=card_ctx)
    coord.save_state(gh, repo, n, cid, st, f"merge refused ({status}); retrying on the next event")
    return coord.say(repo, n, f"merge refused ({status}); will retry on the next event")
