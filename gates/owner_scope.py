"""Narrow what needs the Owner in repositories that opt in.

Two Autoland settings, both off by default and ignored in repositories on the funds path:

- `auto_pins`: a workflow change that only moves trusted actions to verified commits is
  routine, also in a deploy workflow or on an `owner_approval_paths` entry. The pinned
  repository already approved that commit through its own rules.
- `auto_code_paths`: source files below these paths may contain login or token code
  without needing the Owner. List only paths that do not go live when they merge.
  Keys, `.env` files, manifests and other configuration are not source files.

Deleting stored data needs the Owner in every repository.
"""
from __future__ import annotations

import json
import re

from gates.tier_patterns import (
    _USES_RE, TEST_PATH_RE, WORKFLOW_PATH_RE, _matches_rule, is_funds_path_repo, is_trusted_action,
)

# Settings the re-audit needs: the two opt-ins, and what marks a funds-path repository.
AUDIT_KEYS = ("auto_pins", "auto_code_paths", "funds_path_repo", "funds_paths", "unattended_funds_deny_paths")

SOURCE_EXT_RE = re.compile(
    r"\.(?:java|kt|swift|py|m?js|cjs|jsx|tsx?|vue|css|less|scss|html|wxml|wxss|wxs)$", re.I)
DROP_RE = re.compile(r"\b(?:DROP\s+(?:TABLE|COLUMN|DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b", re.I)
# A DELETE that no condition follows, also on the next line. In source code only the usual
# upper-case spelling counts, because "Delete from list" is an ordinary button text.
_DELETE_ALL = (r"\bDELETE\s+FROM\s+[\w.`\"\[\]]+(?![\w.`\"\[\]])"
               r"(?!\s*(?:(?:AS\s+)?\w+\s+)?(?:WHERE|USING|LIMIT|ORDER|JOIN|INNER|LEFT)\b)")
DELETE_ALL_RE = re.compile(_DELETE_ALL)
DELETE_ALL_SQL_RE = re.compile(_DELETE_ALL, re.I)
SQL_FILE_RE = re.compile(r"\.(?:sql|xml)$", re.I)


def _rules(pol: dict, key: str) -> list[str]:
    return [str(rule) for rule in (pol.get(key) or []) if str(rule).strip()]


def opt_ins(read_text, repo: str) -> dict:
    """The audit settings as `Coordinator.policy` layers them: organization file, then repository files.

    `read_text(repo, path, ref)` returns the file, or None. For the monthly re-audit.
    """
    folder = ".github/governance"
    found: dict = {}
    for source, path, key in (
        (f"{repo.split('/')[0]}/.github", f"{folder}/autoland.json", None),
        (repo, f"{folder}/policy.json", "autoland"), (repo, f"{folder}/autoland.json", None),
    ):
        try:
            data = json.loads(read_text(source, path, "HEAD") or "{}")
        except ValueError:
            continue
        layer = data.get(key) if key and isinstance(data, dict) else data
        if isinstance(layer, dict):
            found.update({k: layer[k] for k in AUDIT_KEYS if k in layer})
    return found


def is_auto_code(repo: str, pol: dict, paths: list[str]) -> bool:
    """True when every path is source code that the repository lets agents merge."""
    rules = _rules(pol, "auto_code_paths")
    if not rules or not paths or is_funds_path_repo(repo, pol):
        return False
    return all(SOURCE_EXT_RE.search(p) and any(_matches_rule(p, rule) for rule in rules) for p in paths)


def routine_pin(repo: str, pol: dict, file: dict, head_text, *, parse_fn, trusted, verify_fn) -> bool:
    """True when the file is a workflow that only repins trusted actions to verified commits.

    Autoland always passes verify_fn; the monthly re-audit repeats the rules without it.
    """
    path = str(file.get("filename") or "")
    if (
        pol.get("auto_pins") is not True or is_funds_path_repo(repo, pol)
        or not WORKFLOW_PATH_RE.match(path) or file.get("status") != "modified"
        or not isinstance(head_text, str)
        or any(_matches_rule(path, rule) for key in ("red_paths", "owner_paths") for rule in _rules(pol, key))
    ):
        return False
    pure, pairs, _ = parse_fn(str(file.get("patch") or ""), head_text.splitlines())
    if not pure or not pairs or not all(is_trusted_action(r, trusted) for r, _ in pairs):
        return False
    return verify_fn is None or bool(verify_fn(pairs)[0])


def deletes_data(paths: list[str], added: list[str]) -> bool:
    """True when new non-test lines drop tables or columns, or empty a table."""
    if any(TEST_PATH_RE.search(p) for p in paths):
        return False
    text = "\n".join(added)
    delete_all = DELETE_ALL_SQL_RE if any(SQL_FILE_RE.search(p) for p in paths) else DELETE_ALL_RE
    return bool(DROP_RE.search(text) or delete_all.search(text))


def untrusted_uses(text: str, trusted) -> bool:
    """True when a workflow uses an action outside the trusted list."""
    refs = [ref.split("@", 1)[0].split("/", 2)[:2] for ref in _USES_RE.findall(text)
            if not ref.startswith(("./", "docker://")) and "@" in ref]
    return any(len(parts) == 2 and not is_trusted_action("/".join(parts), trusted) for parts in refs)
