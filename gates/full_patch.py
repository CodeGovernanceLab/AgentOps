"""Read the files a pull request changes, and fill in the diffs GitHub leaves out of its file list."""

import difflib

from gates.codeowners_change import without_stale_rules
from gates.notification_tier import CODEOWNERS_PATH_RE, GOVERNANCE_POLICY_JSON_RE, WORKFLOW_PATH_RE, _patch_is_complete

MAX_CHARS = 2_000_000


def _diff_lines(file: dict, old: str, new: str) -> list[str]:
    """The changed lines, or [] when they do not match the size GitHub reports."""
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0))[2:]
    said = (file.get("additions"), file.get("deletions"))
    net = sum((line[0] == "+") - (line[0] == "-") for line in lines)
    return lines if said == (0, 0) or None not in said and net == said[0] - said[1] else []


def _full(file: dict, read) -> dict:
    """The file entry with its complete patch, or unchanged when the content cannot be compared safely."""
    name, status = str(file.get("filename") or ""), file.get("status")
    if not name or status not in ("added", "modified", "removed") or file.get("previous_filename"):
        return file
    old = "" if status == "added" else read(name, "base")
    new = "" if status == "removed" else read(name, "head")
    # The API returns no text for a binary file and an empty one for a file that is too large.
    if (not old and status != "added") or (not new and status != "removed") or len(old) + len(new) > MAX_CHARS:
        return file
    lines = _diff_lines(file, old, new)
    if not lines:
        return file
    return {**file, "patch": "\n".join(lines), "additions": sum(line[0] == "+" for line in lines),
            "deletions": sum(line[0] == "-" for line in lines)}


def with_full_patches(files: list[dict], read) -> list[dict]:
    """`read(path, side)` returns the text of the file at "base" or "head", or None."""
    return [file if _patch_is_complete(file) else _full(file, read) for file in files]


def rule_file_contents(files: list[dict], read, overrides_path: str = "", read_trees=None) -> tuple[dict, dict]:
    """(base, head): the texts of changed workflows, policies, CODEOWNERS and the central settings.

    `read_trees()` returns the Git trees of the target branch and of the head.
    """
    base, head = {}, {}
    for file in files:
        name = str(file.get("filename") or "")
        if not name or name != overrides_path and not any(
                rx.match(name) for rx in (WORKFLOW_PATH_RE, GOVERNANCE_POLICY_JSON_RE, CODEOWNERS_PATH_RE)):
            continue
        if file.get("status") != "removed":
            head[name] = read(name, "head")
        if file.get("status") != "added":
            base[name] = read(str(file.get("previous_filename") or name), "base")
    for name in base:
        if read_trees and CODEOWNERS_PATH_RE.match(name) and base[name] and head.get(name):
            base[name] = without_stale_rules(base[name], head[name], read_trees())
    return base, head
