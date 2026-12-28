"""Narrow what needs the Owner in repositories that opt in.

Three Autoland settings, all off by default and ignored in repositories on the funds path:

- `auto_pins`: a workflow change that only moves trusted actions to verified commits is
  routine, also in a deploy workflow or on an `owner_approval_paths` entry. The pinned
  repository already approved that commit through its own rules.
- `auto_code_paths`: source files below these paths may contain login or token code
  without needing the Owner. List only paths that do not go live when they merge.
  Keys, `.env` files, manifests and other configuration are not source files.
- `auto_workflows`: an edited unprivileged read-only workflow is routine when it gains
  no secret, permission, environment, trigger, runner or action, and loses no condition.
  Privileged workflows, deploy workflows, `red_paths` and `owner_paths` still need the Owner.

Outside the funds path, a picture, document or test is not a credential because of its name.

Deleting stored data needs the Owner in every repository.
"""
from __future__ import annotations

from collections import Counter
import json
import os
import re

from gates.policy_layers import merge_layers
from gates.tier_patterns import (
    _PRIVILEGED_WORKFLOW_RES, _USES_RE, DEPLOY_WORKFLOW_PATH_RE, DOC_EXT_RE, SAFE_BINARY_EXTS,
    SAFETY_BYPASS_RE, SECRETS_IAM_DIFF_RE, SECRETS_IAM_PATH_RE, TEST_PATH_RE, WORKFLOW_PATH_RE, _matches_rule,
    _norm_path, is_deploy_workflow_content, is_funds_path_repo, is_trusted_action, privileged_workflow_reason,
)

# Settings the re-audit needs: the opt-ins, the protected paths, and what marks a funds-path repository.
AUDIT_KEYS = ("auto_pins", "auto_code_paths", "auto_workflows", "red_paths", "owner_paths",
              "funds_path_repo", "funds_paths", "unattended_funds_deny_paths")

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


def settings_reader(read_file, token_for, tokens: dict):
    """A `read_text(repo, path, ref)` for `opt_ins` that keeps one token per account."""
    def read_text(repo, path, ref):
        owner = repo.split("/")[0]
        if owner not in tokens:
            tokens[owner] = token_for(owner)
        return read_file(tokens[owner], repo, path, ref)
    return read_text


def opt_ins(read_text, repo: str) -> dict:
    """The audit settings as `Coordinator.policy` layers them: organization, repository, private Owner overrides.

    `read_text(repo, path, ref)` returns the file, or None. For the monthly re-audit.
    """
    def read(source, path):
        try:
            data = json.loads(read_text(source, path, "HEAD") or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    public = ".github/governance"
    folder = "governance" if read(repo, "governance/policy.json") else public
    policy = read(repo, f"{folder}/policy.json")
    private = os.environ.get("AGENTOPS_POLICY_OVERRIDES_REPO", "").strip()
    path = os.environ.get("AGENTOPS_POLICY_OVERRIDES_PATH", "").strip() or "autoland/policy-overrides.json"
    overrides = {name.lower(): layer for name, layer in (read(private, path) if private else {}).items()}
    layers = [
        read(f"{repo.split('/')[0]}/.github", f"{public}/autoland.json"),
        policy.get("autoland"), read(repo, f"{folder}/autoland.json"), overrides.get(repo.lower()),
    ]
    found = merge_layers({}, [
        {k: layer[k] for k in AUDIT_KEYS if k in layer} if isinstance(layer, dict) else {} for layer in layers
    ], owner_layer_start=3)
    if policy.get("owner_approval_paths"):
        found["_owner_approval_paths"] = policy["owner_approval_paths"]
    return found


def is_auto_code(repo: str, pol: dict, paths: list[str]) -> bool:
    """True when every path is source code that the repository lets agents merge."""
    rules = _rules(pol, "auto_code_paths")
    if not rules or not paths or is_funds_path_repo(repo, pol):
        return False
    return all(SOURCE_EXT_RE.search(p) and any(_matches_rule(p, rule) for rule in rules) for p in paths)


def plain_names(repo: str, pol: dict, paths: list[str]) -> bool:
    """True when every path is a picture, document or test source, so a word like "secret" is only a name."""
    if not paths or is_funds_path_repo(repo, pol):
        return False
    return all(p.lower().endswith(SAFE_BINARY_EXTS) or DOC_EXT_RE.search(p)
               or TEST_PATH_RE.search(p) and SOURCE_EXT_RE.search(p) for p in paths)


def credential_change(repo: str, pol: dict, paths: list[str], changed: list[str]) -> tuple[str, bool]:
    """Return (reason, is_diff) when this file is a credential or access change, else ("", False).

    Diff-based IAM/secret/OIDC matches take precedence over path matches so `auto_code_paths`
    can never downgrade them.
    """
    if plain_names(repo, pol, paths):
        return "", False
    if not all(DOC_EXT_RE.search(p) for p in paths) and any(SECRETS_IAM_DIFF_RE.search(ln) for ln in changed):
        return "diff touches secrets/IAM/OIDC in", True
    if any(SECRETS_IAM_PATH_RE.search(_norm_path(p)) for p in paths):
        return "touches secrets/IAM/auth path", False
    return "", False


# Lines that grant something: a new one needs the Owner.
_TRIGGER_RE = re.compile(
    r"^\s*['\"]?(?:pull_request|issue_comment|issues|discussion\w*|repository_dispatch|workflow_call|fork|watch|"
    r"push|schedule|workflow_dispatch|release|merge_group)\b")
_GRANT_RES = (*(rx for rx, _ in _PRIVILEGED_WORKFLOW_RES), _USES_RE, _TRIGGER_RE,
              re.compile(r"\bruns-on\b|\bgithub\.token\b|^\s*['\"]?on['\"]?\s*:"))
# Lines that hold something back: losing one needs the Owner.
_GUARD_RE = re.compile(r"^\s*(?:-\s+)?['\"]?(?:if|needs|branches|permissions|environment)['\"]?\s*:|:\s*(?:read|none)\b")


def _count(text: str, patterns) -> Counter:
    lines = (re.sub(r"\s+#.*$", "", line) for line in text.splitlines() if not line.lstrip().startswith("#"))
    return Counter(" ".join(line.split()) for line in lines if any(rx.search(line) for rx in patterns))


def _guards(text: str) -> Counter:
    """Each condition with the lines below it, because an `if` or a branch list can span several lines."""
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    found = Counter()
    for i, line in enumerate(lines):
        if not _GUARD_RE.search(line):
            continue
        depth, block = len(line) - len(line.lstrip()), [line.strip()]
        for below in lines[i + 1:]:
            indent = len(below) - len(below.lstrip())
            if indent < depth or indent == depth and not below.lstrip().startswith("- ") or line.lstrip().startswith("- ") and indent <= depth + 2:
                break
            block.append(below.strip())
        found["\n".join(block)] += 1
    return found


def _workflow_blocked(repo: str, pol: dict, path: str, base_text: str, head_text: str) -> bool:
    if any(_matches_rule(path, rule) for key in ("red_paths", "owner_paths", "_owner_approval_paths")
           for rule in _rules(pol, key)):
        return True
    if is_deploy_workflow_content(base_text) or is_deploy_workflow_content(head_text):
        return True
    return bool(privileged_workflow_reason(base_text) or privileged_workflow_reason(head_text))


def routine_workflow(repo: str, pol: dict, file: dict, base_text, head_text) -> bool:
    """True when an edited unprivileged workflow can do no more than before and keeps every condition."""
    path = str(file.get("filename") or "")
    if (
        pol.get("auto_workflows") is not True or is_funds_path_repo(repo, pol)
        or not WORKFLOW_PATH_RE.match(path) or DEPLOY_WORKFLOW_PATH_RE.match(path)
        or file.get("status") != "modified" or file.get("previous_filename")
        or not isinstance(base_text, str) or not isinstance(head_text, str)
        or _workflow_blocked(repo, pol, path, base_text, head_text)
    ):
        return False
    gained = _count(head_text, (*_GRANT_RES, SAFETY_BYPASS_RE)) - _count(base_text, (*_GRANT_RES, SAFETY_BYPASS_RE))
    lost = _guards(base_text) - _guards(head_text)
    return not gained and not lost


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


def routine_change(repo: str, pol: dict, file: dict, base_text, head_text, *, parse_fn, trusted, verify_fn):
    """(reason, category) when an opted-in repository's workflow change is routine, else None."""
    name = str(file.get("filename") or "")
    if routine_pin(repo, pol, file, head_text, parse_fn=parse_fn, trusted=trusted, verify_fn=verify_fn):
        return f"SHA-only pin bump of trusted action(s) in `{name}`", "trusted_action_sha_pin"
    if routine_workflow(repo, pol, file, base_text, head_text):
        return f"workflow edit without new access in `{name}`", "workflow_routine"
    return None


def deletes_data(paths: list[str], added: list[str]) -> bool:
    """True when new non-test lines drop tables or columns, or empty a table."""
    if paths and all(TEST_PATH_RE.search(p) for p in paths):
        return False
    text = "\n".join(added)
    delete_all = DELETE_ALL_SQL_RE if any(SQL_FILE_RE.search(p) for p in paths) else DELETE_ALL_RE
    return bool(DROP_RE.search(text) or delete_all.search(text))


def untrusted_uses(text: str, trusted) -> bool:
    """True when a workflow uses an action outside the trusted list."""
    refs = [ref.split("@", 1)[0].split("/", 2)[:2] for ref in _USES_RE.findall(text)
            if not ref.startswith(("./", "docker://")) and "@" in ref]
    return any(len(parts) == 2 and not is_trusted_action("/".join(parts), trusted) for parts in refs)
