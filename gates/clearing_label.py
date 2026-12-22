"""Keep `agent-approved` tied to the head Autoland has just judged.

PrGovernance accepts the label only for the head it was added on and records that in
the `clearing-label` status. After a new push the old label is still on the pull
request, so adding it again does nothing and the gate would wait forever.
"""
from __future__ import annotations

LABEL = "agent-approved"
RECORD_CONTEXT = "clearing-label"


def clear_label(coord, gh, repo: str, n: int, labels, cid, st: dict, sha: str, statuses: dict) -> bool:
    """Add the label, or renew one from an older head; return False when there is nothing to do.

    Call only after this head qualified for an approval without the Owner. A completed
    renewal is recorded and not repeated for that head, so a slow gate cannot cause
    repeated label changes. A failed call is not recorded: the next evaluation retries.
    """
    if LABEL not in labels:
        coord.label(gh, repo, n, labels, add=[LABEL])
        return True
    if RECORD_CONTEXT in statuses or st.get("label_renewed_head") == sha:
        return False
    path = f"/repos/{repo}/issues/{n}/labels"
    removed, _ = coord.act(gh, "DELETE", f"{path}/{LABEL}")
    if removed >= 300 and removed != 404:
        return False
    added, _ = coord.act(gh, "POST", path, {"labels": [LABEL]})
    if added >= 300:
        return False
    st["label_renewed_head"] = sha
    coord.save_state(gh, repo, n, cid, st, "renewed `agent-approved` for the new head")
    return True
