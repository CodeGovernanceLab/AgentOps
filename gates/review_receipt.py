"""Parse AI review receipt markers emitted by review bots (aligned with PrGovernance)."""
from __future__ import annotations

import json
import re

MARKER_RE = re.compile(
    r"<!--\s*(ai-review-receipt:v1|codex-review-receipt:v1|codex-review-state:v1)\s+(\{.*?\})\s*-->",
    re.S,
)
CODEX_BADGE_RE = re.compile(r"!\[(P[0-3])\s+Badge\]", re.I)


def extract_codex_badge_severities(body: str) -> list[str]:
    """Extract normalized P0-P3 severities from Codex inline review badge markdown."""
    return [m.group(1).upper() for m in CODEX_BADGE_RE.finditer(body or "")]


def _normalize_codex_state(code_review: dict) -> dict | None:
    sha = code_review.get("commit_sha")
    if not isinstance(sha, str) or not sha:
        return None
    status = code_review.get("status")
    status_str = status if isinstance(status, str) else ""
    unresolved = code_review.get("has_unresolved_findings")
    if status_str == "completed" and not isinstance(unresolved, bool):
        return None
    normalized = {
        "commit_sha": sha,
        "status": status_str,
        "unresolved_findings": unresolved if isinstance(unresolved, bool) else False,
        "provider": "codex",
    }
    for key in ("coverage", "findings", "max_severity", "provider", "vendor", "model", "should_be_red", "tier"):
        if key in code_review:
            normalized[key] = code_review[key]
    return normalized


def _normalize_receipt(marker: str, review: dict) -> dict | None:
    sha = review.get("commit_sha")
    if not isinstance(sha, str) or not sha:
        return None
    normalized = dict(review)
    if marker == "codex-review-receipt:v1":
        status = normalized.get("status")
        if not isinstance(status, str) or not status:
            normalized["status"] = "completed"
        if not normalized.get("provider"):
            normalized["provider"] = "codex"
    return normalized


def parse_review_receipt(body: str) -> dict | None:
    """Extract and normalize a single supported review marker from a comment body."""
    matches = list(MARKER_RE.finditer(body or ""))
    if len(matches) != 1:
        return None
    marker, raw_json = matches[0].group(1), matches[0].group(2)
    try:
        payload = json.loads(raw_json)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if marker == "codex-review-state:v1":
        code_review = payload.get("code_review")
        return _normalize_codex_state(code_review) if isinstance(code_review, dict) else None
    review = payload.get("review")
    return _normalize_receipt(marker, review) if isinstance(review, dict) else None


def ai_review_flags(mode: str) -> tuple[bool, bool]:
    """Return (uses_advisory_wait, blocks_severe_findings) for a policy ai_review mode."""
    return mode in ("advisory", "block-severe"), mode == "block-severe"


def should_collect_findings(advisory: bool, block_severe: bool) -> bool:
    """Return True when findings from a valid receipt may block landing."""
    return (not advisory) or block_severe


def should_wait_advisory(advisory: bool, found, wait_ai: bool, blockers: list, ms: str, labels: set[str],
                         needs_human: str, owner_ok: str) -> bool:
    """Return True when Autoland should wait in the advisory AI window before merging."""
    return bool(advisory and not found and wait_ai and not blockers
                and not (ms == "behind" and needs_human in labels and owner_ok not in labels))


# The fix worker accepts the first AI receipt and a short head SHA.
# Autoland's parse_review_receipt above requires a single marker.
AI_RECEIPT_MARK = "ai-review-receipt:v1"
AI_RECEIPT_RE = re.compile(r"<!--\s*ai-review-receipt:v1\s*(\{.*?\})\s*-->", re.S)


def matches_head_sha(commit_sha: str, head_sha: str) -> bool:
    if not head_sha:
        return True
    csha = (commit_sha or "").strip().lower()
    return len(csha) >= 7 and head_sha.lower().startswith(csha[:12])


def receipt_matches_head(body, head_sha):
    if not head_sha:
        return True
    match = AI_RECEIPT_RE.search(body)
    if not match:
        return False
    try:
        receipt = json.loads(match.group(1))
        commit = (receipt.get("review") or {}).get("commit_sha")
    except (ValueError, AttributeError):
        return False
    return matches_head_sha(commit, head_sha)
