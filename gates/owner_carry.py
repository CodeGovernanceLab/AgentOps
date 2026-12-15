"""Same-diff carry-forward of `owner-approved` across a clean base update.

An owner approval is bound to one head. It may carry to a new head only when the
PR's own diff (`merge-base(base, head)..head`) is byte-identical for the approved
head and the new head. The id below hashes that diff and drops only what a base
update can move without touching the PR's own change: blob ids on `index` lines
of text files, hunk start lines and hunk function context. Whitespace, context
lines, modes, renames and the blob ids of binary files stay in the id, so any
other difference, such as a conflict-resolution edit, changes it.

The same algorithm runs in PrGovernance (`pr-governance/scripts/carry_forward.cjs`)
so both gates agree on what "the same diff" means.
"""
from __future__ import annotations

import hashlib
import json
import re

MAX_DIFF_BYTES = 16 * 1024 * 1024
_HUNK = re.compile(r"^@@ -\d+((?:,\d+)?) \+\d+((?:,\d+)?) @@")
_INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+")


def normalized_patch_id(diff) -> str | None:
    """SHA-256 of the normalized diff, or None when the diff is missing or unusable."""
    if not isinstance(diff, str) or not diff.startswith("diff --git "):
        return None
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        return None
    out: list[str] = []
    for section in re.split(r"(?m)^(?=diff --git )", diff):
        if not section:
            continue
        lines = re.sub(r"\n\Z", "", section).split("\n")
        # A binary change has no hunk, so its blob ids are the only content evidence.
        binary = any(
            line == "GIT binary patch" or re.fullmatch(r"Binary files .* differ", line) for line in lines
        )
        in_hunk = False
        for line in lines:
            hunk = _HUNK.match(line)
            if hunk:
                in_hunk = True
                out.append(f"@@ -{hunk.group(1)} +{hunk.group(2)} @@")
            elif not in_hunk and not binary and _INDEX.match(line):
                continue
            else:
                out.append(line)
    return hashlib.sha256(json.dumps(out, separators=(",", ":")).encode()).hexdigest()


def carried_record(approved_sha: str, head_sha: str, patch_id: str) -> dict:
    """What the PR state comment keeps about a carried approval."""
    return {"old_head": approved_sha, "new_head": head_sha, "patch_id": patch_id, "result": "carried"}


def carried_note(record, head_sha: str) -> str:
    """Summary suffix for the current head, empty when the record is for another head."""
    if not isinstance(record, dict) or record.get("new_head") != head_sha or record.get("result") != "carried":
        return ""
    return (
        f"; owner-approved carried {str(record.get('old_head'))[:7]}->{head_sha[:7]},"
        f" patch-id {str(record.get('patch_id'))[:12]}"
    )
