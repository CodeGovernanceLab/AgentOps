"""Trial of an AI approval lane: record what two vendors would have decided on RED pull requests.

Nothing here approves, labels, merges or delays anything. Autoland stores the record
in its state comment and the weekly report counts it, so the Owner can compare the
lane with real merges before any approval rule changes.
"""
from __future__ import annotations

import json
import urllib.request

from gates.cross_vendor_review import (
    build_diff_excerpt,
    evaluate_yellow_quorum,
    resolve_yellow_vendor_b_candidates,
    run_api_reviewer,
)

# Categories two AI reviewers could decide. Anything else, including a category
# added later, stays with the Owner.
LANE_CATEGORIES = frozenset({
    "coordinator_self", "governance_code", "workflow_edit", "production_deploy", "static_site_deploy",
    "ordinary_code", "ordinary_docs", "dependabot_patch_minor", "trusted_action_sha_pin", "workflow_version_bump",
})
# Files that decide who may approve or what may merge. A lane must not rewrite its own rules.
APPROVAL_RULE_PATHS = (
    "gates/", "bin/agentops-autoland", "bin/agentops-token", "router/src/owner_", "router/src/permit_",
    "router/src/batch", "router/src/telegram", "router/src/deploy_", "router/src/signature",
    "pr-governance/", "local/", "broker/", ".github/governance/", ".github/workflows/autoland.yml",
    ".github/workflows/risk-gate.yml",
)
# Real YELLOW reviews share the gateway budget; the trial stops before it can starve them.
BUDGET_RESERVE_USD = 5.0
RETRY_DECISIONS = frozenset({"no_receipt", "paused"})
HUMAN, WOULD_MERGE, WOULD_BLOCK = "human", "would_merge", "would_block"


def human_reason(tier_info: dict, pr_files: list[dict], *, funds_repo: bool) -> str:
    """Return why the Owner must decide this pull request, or "" when the lane could."""
    categories = set(tier_info.get("categories") or [])
    reserved = sorted(categories - LANE_CATEGORIES)
    if tier_info.get("uncertain") or not categories or reserved:
        return f"category: {', '.join(reserved) or 'uncertain'}"
    if funds_repo and "production_deploy" in categories:
        return "deploys a trading repository"
    if any(str(r).startswith("adds privileged workflow") for r in tier_info.get("reasons") or []):
        return "adds a privileged workflow"
    for item in pr_files or []:
        for key in ("filename", "previous_filename"):
            if str(item.get(key) or "").startswith(APPROVAL_RULE_PATHS):
                return "changes approval rules"
    return ""


def remaining_budget_usd(cfg: dict, opener=urllib.request.urlopen) -> float:
    base, token = str(cfg.get("AI_GATEWAY_URL") or "").rstrip("/"), str(cfg.get("AI_GATEWAY_TOKEN") or "")
    if not base.startswith("https://") or not token:
        return 0.0
    req = urllib.request.Request(f"{base}/v1/quota", headers={"User-Agent": "agentops-autoland"})
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    with opener(req, timeout=10) as resp:
        quota = json.loads(resp.read())
    return float(quota["monthly_budget_remaining_usd"]) if quota.get("sufficient") else 0.0


def second_review(cfg: dict, *, repo: str, n: int, tier_info: dict, pr_files: list[dict], redact_fn,
                  budget_fn=remaining_budget_usd, review_fn=None) -> dict | None:
    """Ask the gateway for the second vendor; None when the trial budget is used up."""
    if budget_fn(cfg) <= BUDGET_RESERVE_USD:
        return None
    chars = len(build_diff_excerpt(pr_files, redact_fn=redact_fn)) + 600
    candidates, _, _ = resolve_yellow_vendor_b_candidates(cfg, prompt_chars=chars)
    endpoint = next((c for c in candidates if c["source_slot"] == "gateway.review"), None)
    if endpoint is None:
        return None
    return run_api_reviewer(
        endpoint, repo=repo, pr_num=n, tier_reasons=tier_info.get("reasons") or [], pr_files=pr_files,
        blocking_threshold="P1", redact_fn=redact_fn, review_fn=review_fn,
    )


def trial_record(previous, *, sha: str, tier_info: dict, pr_files: list[dict], funds_repo: bool,
                 receipts: list[dict], second_review_fn) -> dict:
    """Return the compact record for this head, reusing a final one."""
    head = sha[:12]
    if isinstance(previous, dict) and previous.get("head") == head and previous.get("decision") not in RETRY_DECISIONS:
        return previous

    def record(decision: str, why: str = "") -> dict:
        return {"head": head, "decision": decision, "why": " ".join(why.split())[:160]}

    why = human_reason(tier_info, pr_files, funds_repo=funds_repo)
    if why:
        return record(HUMAN, why)
    first = evaluate_yellow_quorum(receipts)
    if first["blockers"]:
        return record(WOULD_BLOCK, first["reason"])
    if not first["vendors"]:
        return record("no_receipt")
    verdict = second_review_fn()
    if verdict is None:
        return record("paused")
    final = evaluate_yellow_quorum([*receipts, verdict])
    if final["decision"] == "approve":
        return record(WOULD_MERGE, "+".join(final["vendors"]))
    if final["blockers"]:
        return record(WOULD_BLOCK, final["reason"])
    return record("no_second_review", str(verdict.get("reason") or ""))


def lane_decision(state: dict) -> str:
    """Read the recorded decision from Autoland's state comment."""
    lane = state.get("ai_lane")
    return str(lane.get("decision") or "") if isinstance(lane, dict) else ""


def trial_suffix(entry: dict) -> str:
    return f" — AI: {entry['ai_lane']}" if entry.get("ai_lane") else ""


def trial_lines(groups: dict[str, list[dict]], *, zh: bool, prefix: str = "") -> list[str]:
    """The report line for all merged entries; empty while the trial has no records."""
    decisions = [e["ai_lane"] for entries in groups.values() for e in entries if e.get("ai_lane")]
    if not decisions:
        return []
    merge, block, human = (decisions.count(d) for d in (WOULD_MERGE, WOULD_BLOCK, HUMAN))
    other = len(decisions) - merge - block - human
    if zh:
        return [f"{prefix}AI 审批试运行（不影响合并）：会放行 {merge}，会拦下 {block}，必须人工 {human}，未得出结论 {other}"]
    return [f"{prefix}AI lane trial (no effect on merges): would merge {merge}, would block {block}, "
            f"Owner only {human}, undecided {other}"]
