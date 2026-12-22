"""Who the monthly audit asks, and how long it may take, so findings made so far still get reported."""
from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor

# monthly-audit.yml allows 20 minutes. Looking up the candidates takes a few of them, and the
# last item may still need 90 seconds for its models.
AUDIT_SECONDS = 13 * 60
CANDIDATES_PER_OWNER = 60
# Two independent opinions. These gateway scenarios have a fixed vendor and no fallback.
GATEWAY_FLAGSHIPS = (("flagship_audit", "openai"), ("flagship_second", "anthropic"))


def within_budget(items: list, *, seconds: float = AUDIT_SECONDS, clock=time.monotonic, out=print):
    """Yield items in order until the time is used up, and say how many were left out."""
    started = clock()
    for index, item in enumerate(items):
        if clock() - started >= seconds:
            out(f"::warning::Audit time used up; {len(items) - index} of {len(items)} sampled pull requests were not audited.")
            return
        yield item


def call_in_parallel(models: list[dict], call) -> dict[int, Future]:
    """Ask every model at once; return finished futures keyed by `id(model)`."""
    with ThreadPoolExecutor(max_workers=max(1, len(models))) as pool:
        return {id(model): pool.submit(call, model) for model in models}


def gateway_flagships(env: dict) -> list[tuple[str, str, str, str, str]]:
    """Return (slot, url, token, scenario, vendor) per opinion; empty without a gateway."""
    base = str(env.get("AI_GATEWAY_URL") or "").strip().rstrip("/")
    token = str(env.get("AI_GATEWAY_TOKEN") or "").strip()
    if not base or not token:
        return []
    return [(f"gateway.{scenario}", f"{base}/v1/chat/completions", token, scenario, vendor)
            for scenario, vendor in GATEWAY_FLAGSHIPS]


def answer_lines(results: list[dict]) -> list[str]:
    """Say how many model answers were usable, so "0 flagged" is not read as "checked"."""
    reviews = [review for r in results for review in ((r.get("consensus_report") or {}).get("reviews") or {}).values()]
    usable = sum(review.get("status") == "completed" for review in reviews)
    if not reviews:
        return ["- Usable model answers: **none, rule check only**"]
    lines = [f"- Usable model answers: **{usable} of {len(reviews)}**"]
    errors = sorted({error for r in results for error in r.get("audit_errors") or []})
    return lines + [f"- Warning: unusable answer: `{error}`" for error in errors[:5]]
