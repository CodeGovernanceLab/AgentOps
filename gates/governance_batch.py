"""Combined Telegram summary builder for governance PR batches (D3).

Sends the Owner ONE combined summary message per batch of governance PRs, each
item carrying its own approve link (and optional SHA-bound inline approve button),
instead of emitting one individual Telegram card per PR.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

MAX_TELEGRAM_TEXT = 3800


def governance_batch_fingerprint(items: list[dict[str, Any]]) -> str:
    canonical = sorted(
        (
            str(it.get("repo") or ""),
            int(it.get("number") or 0),
            str(it.get("head_sha") or "")[:40],
            str(it.get("tier") or "RED").upper(),
        )
        for it in (items or [])
    )
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def build_governance_batch_messages(
    items: list[dict[str, Any]],
    *,
    batch_title: str = "Governance PR Batch Summary",
    max_chars: int = MAX_TELEGRAM_TEXT,
    sign_approve_callback: Callable[[str, int, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Format a batch of governance PRs into one (or chunked <=3800-char) Telegram payload."""
    clean_items = [it for it in (items or []) if isinstance(it, dict) and it.get("repo") and it.get("number")]
    if not clean_items:
        return []

    def _item_line(idx: int, it: dict[str, Any]) -> str:
        repo = str(it["repo"])
        num = int(it["number"])
        tier = str(it.get("tier") or "RED").strip().upper()
        title = str(it.get("title") or "").strip().replace("\n", " ")[:90]
        sha7 = str(it.get("head_sha") or "")[:7]
        pr_url = str(it.get("url") or f"https://github.com/{repo}/pull/{num}")
        approve_url = str(it.get("approve_url") or pr_url)
        sha_part = f" `{sha7}`" if sha7 else ""
        return f"{idx}. [{tier}] {repo}#{num}{sha_part} — {title}\n   Approve: {approve_url}"

    def _item_button(idx: int, it: dict[str, Any]) -> list[dict[str, str]]:
        repo = str(it["repo"])
        num = int(it["number"])
        sha = str(it.get("head_sha") or "")
        pr_url = str(it.get("approve_url") or it.get("url") or f"https://github.com/{repo}/pull/{num}")
        short_repo = repo.split("/", 1)[-1]
        if sign_approve_callback and sha:
            return [
                {"text": f"✅ Approve {idx} ({short_repo}#{num})", "callback_data": sign_approve_callback(repo, num, sha)},
                {"text": f"🔗 Open #{num}", "url": pr_url},
            ]
        return [{"text": f"🔗 Review / Approve {idx} ({short_repo}#{num})", "url": pr_url}]

    chunks: list[list[tuple[int, dict[str, Any], str]]] = []
    cur: list[tuple[int, dict[str, Any], str]] = []
    header_overhead = len(batch_title) + 80
    cur_len = header_overhead
    for idx, it in enumerate(clean_items, start=1):
        line = _item_line(idx, it)
        if cur and cur_len + len(line) + 1 > max_chars:
            chunks.append(cur)
            cur = []
            cur_len = header_overhead
        cur.append((idx, it, line))
        cur_len += len(line) + 1
    if cur:
        chunks.append(cur)

    total_parts = len(chunks)
    messages: list[dict[str, Any]] = []
    for part_no, group in enumerate(chunks, start=1):
        suffix = f" ({part_no}/{total_parts})" if total_parts > 1 else ""
        header = f"📋 {batch_title}{suffix} — {len(clean_items)} PR(s)"
        lines = [header, ""]
        keyboard: list[list[dict[str, str]]] = []
        for idx, it, line in group:
            lines.append(line)
            keyboard.append(_item_button(idx, it))
        messages.append(
            {
                "text": "\n".join(lines),
                "reply_markup": {"inline_keyboard": keyboard},
                "item_count": len(group),
                "fingerprint": governance_batch_fingerprint(clean_items),
            }
        )
    return messages
