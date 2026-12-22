"""Keep a sequential audit inside its job's time limit, so findings made so far still get reported."""
from __future__ import annotations

import time

# monthly-audit.yml allows 20 minutes; the last item may still need two 90-second model calls.
AUDIT_SECONDS = 15 * 60


def within_budget(items: list, *, seconds: float = AUDIT_SECONDS, clock=time.monotonic, out=print):
    """Yield items in order until the time is used up, and say how many were left out."""
    started = clock()
    for index, item in enumerate(items):
        if clock() - started >= seconds:
            out(f"::warning::Audit time used up; {len(items) - index} of {len(items)} sampled pull requests were not audited.")
            return
        yield item
