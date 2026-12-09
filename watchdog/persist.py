"""The on-disk contracts the watchdog and the repair worker share.

Two things were written twice. `state.json` and every incident record were each
sealed with their own copy of "temporary file, fsync, chmod 0600, rename", so a
fix to that recipe in one store would leave the other one unprotected. And the
state directory was spelled out in five places across two CLIs: the worker only
sees incidents the watchdog wrote under that exact path, so a typo on one side
would not fail, it would quietly stop the diagnosis loop.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


STATE_DIRECTORY = ".local/state/pigbibi-actions-watchdog"


def state_root() -> Path:
    """Resolved at call time, so the path follows the process's own HOME."""

    return Path.home() / STATE_DIRECTORY


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Replace `path` with `payload`, or leave the previous content intact.

    The result is 0600: a record carries job names and error text, and both
    units run as a user whose home is not necessarily private.
    """

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".json", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
