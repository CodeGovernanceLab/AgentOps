"""Keep a sequential audit inside its job's time limit, so findings made so far still get reported."""
from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor

# monthly-audit.yml allows 20 minutes; the last item may still need 90 seconds for its models.
AUDIT_SECONDS = 15 * 60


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
