"""The structured log record every unit writes.

journald and whoever greps it read one JSON object per line with a fixed shape.
Both entry points had their own copy of that shape, so a change to it — an extra
field, a different clock — was two edits that could drift apart silently.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime


def emit(event: str, **fields: object) -> None:
    payload = {
        "time": datetime.now(UTC).isoformat(),
        "event": event,
        **fields,
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)
