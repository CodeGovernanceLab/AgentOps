"""Read-only GitHub requests for the scheduled reports: retry a hiccup, and read only what is needed."""
from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request


def _worth_retrying(err: Exception) -> bool:
    if isinstance(err, urllib.error.HTTPError):
        return err.code >= 500
    return isinstance(err, (urllib.error.URLError, TimeoutError, ConnectionError))


def read_json(req: urllib.request.Request, *, attempts: int = 3, sleep=time.sleep, opener=None) -> tuple[int, object, str]:
    """Return (status, parsed body, Link header); a timeout or server error is tried again."""
    if req.get_method() != "GET":
        attempts = 1  # a write may have happened before the answer was lost
    for attempt in range(1, attempts + 1):
        try:
            with (opener or urllib.request.urlopen)(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None), (resp.headers.get("Link") or "" if resp.headers else "")
        except Exception as err:
            if attempt == attempts or not _worth_retrying(err):
                raise
            sleep(2 * attempt)
    raise AssertionError("unreachable")


def audit_candidates(found: list[dict], *, seed: str, limit: int) -> list[dict]:
    """A stable random subset of search results that the Owner did not approve.

    A month has thousands of merges and each needs two more requests, so reading all of
    them would use up the job before the audit starts.
    """
    def approved(item: dict) -> bool:
        return any((label.get("name") if isinstance(label, dict) else label) == "owner-approved" for label in item.get("labels") or [])

    open_to_audit = sorted((it for it in found if not approved(it)), key=lambda it: (str(it.get("repository_url")), it.get("number") or 0))
    if len(open_to_audit) <= limit:
        return open_to_audit
    return random.Random(seed).sample(open_to_audit, limit)
