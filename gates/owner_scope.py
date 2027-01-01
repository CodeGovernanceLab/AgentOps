"""Judge a change by its effect, with the same rules in every repository.

The Owner decides what moves real money, gives new access, deletes data, loosens a rule, or goes
live without a way back. Everything else merges once its checks pass; the weekly fix run and the
monthly audit look at it afterwards. These rules find the files that need the Owner:

- Money rules (approval files, live switches, limits, deploy files, login code) apply on the funds
  path, where they can move real money. Elsewhere the same words are ordinary code.
- A key file, an `.env` file and a permission file that is not code are credentials everywhere, and
  so is a new line that grants cloud access.
- Workflows are judged by `gates/workflow_effect.py`.
- A change of the central settings that only registers timers or watches is routine.

A repository can be stricter (`auto_pins: false`, `auto_workflows: false`, `red_paths`,
`owner_paths`, a file named in `owner_approval_paths`). `deploy_paths` (what `merge_deploys`
publishes) and `auto_rollback` (a failed release returns to the version before it) state facts
about one repository; adding them is a loosening and needs the Owner.
"""
from __future__ import annotations

import json
import os
import re

from gates.policy_layers import merge_layers
from gates.tier_patterns import (
    APPROVAL_PATH_RE, DEPLOY_PATH_RE, DEPLOY_WORKFLOW_PATH_RE, DOC_EXT_RE, IAM_DIFF_RE, MONEY_TRADING_DIFF_RE,
    SAFE_BINARY_EXTS, SECRETS_IAM_DIFF_RE, SECRETS_IAM_PATH_RE, TEST_PATH_RE, WORKFLOW_PATH_RE, _matches_rule, _norm_path,
    is_funds_path_repo, is_trusted_action,
)
from gates.workflow_effect import money_workflow

# Settings the re-audit needs: the exceptions, the protected paths, and what marks a funds-path repository.
AUDIT_KEYS = ("auto_pins", "auto_workflows", "red_paths", "owner_paths",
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
# Most databases accept TRUNCATE without TABLE. Only in SQL files: elsewhere it is an ordinary word.
TRUNCATE_SQL_RE = re.compile(r"(?:^|;|>)\s*TRUNCATE\s+(?!TABLE\b)[\w.`\"\[\]]+\s*(?:;|,|<|$|\b(?:CASCADE|RESTART|RESTRICT)\b)", re.I | re.M)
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


def central_settings() -> tuple[str, str]:
    """(repository, path) of the private central settings; the repository is empty when none is set."""
    return (os.environ.get("AGENTOPS_POLICY_OVERRIDES_REPO", "").strip(),
            os.environ.get("AGENTOPS_POLICY_OVERRIDES_PATH", "").strip() or "autoland/policy-overrides.json")


def overrides_path_in(repo: str) -> str:
    """The path of the central settings when this repository holds them, else an empty string."""
    private, path = central_settings()
    return path if private and repo.lower() == private.lower() else ""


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
    private, path = central_settings()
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


def is_test_source(paths: list[str]) -> bool:
    """True when every path is the source of a test. Test data such as frozen results is not."""
    return bool(paths) and all(TEST_PATH_RE.search(p) and SOURCE_EXT_RE.search(p) for p in paths)


def approval_file(paths: list[str]) -> bool:
    """True when this may be an approval or a frozen decision, and not a screen or test about one."""
    return not is_test_source(paths) and any(
        APPROVAL_PATH_RE.search(_norm_path(p)) or APPROVAL_PATH_RE.search(p) for p in paths)


def money_change(paths: list[str], changed: list[str]) -> bool:
    """True when a changed line names a live switch, a trading limit or a risk tier. Tests and records only mention one."""
    return not all(TEST_PATH_RE.search(p) or p.startswith("docs/") for p in paths) and any(MONEY_TRADING_DIFF_RE.search(line) for line in changed)


def plain_names(paths: list[str]) -> bool:
    """True when every path is a picture, document or test source, so a word like "secret" is only a name."""
    return bool(paths) and all(
        p.lower().endswith(SAFE_BINARY_EXTS) or DOC_EXT_RE.search(p) or is_test_source([p]) for p in paths)


# In source code `secrets` alone is an ordinary word and the name of a Python module.
_PLAIN_SECRETS_RE = re.compile(r"\bsecrets\b(?!\s*[.\[]\s*['\"]?[A-Z][A-Z0-9_]{2})")
# Words of code that decides who gets in. A file below `auth/` without such a change is ordinary code.
_ACCESS_RE = re.compile(
    r"auth|permi(?:t|ssion)|passw|credential|login|log_?in|sign_?in|session|cookie|jwt|bearer|csrf|cors|origin|"
    r"role|admin|allow|deny|forbid|grant|bypass|anonym|verif|signature|encrypt|decrypt|expir|"
    r"(?:access|refresh|api|client|private|secret|signing|session)[_-]?(?:token|key|secret)|token\w*\s*[(=:]", re.I)
_DECISION_RE = re.compile(
    r"\b(?:if|else|elif|unless|when|switch|guard|return|throw|raise|assert|abort|40[13]|(?:check|valid|ensure)\w*)\b|"
    r"[&|]{2}|\?\s")
# What a visitor sees. The server decides who gets in, not the page.
_PAGE_RE = re.compile(r"\.(?:css|less|scss|wxss|html|vue|[jt]sx|wxml)$", re.I)


def _about_access(paths: list[str], changed: list[str], source: bool) -> bool:
    """True when a file named after access is no source code, is moved, or changes in what it decides."""
    names = [_norm_path(p) for p in paths]
    if not any(SECRETS_IAM_PATH_RE.search(name) for name in names):
        return False
    decides = any(SECRETS_IAM_PATH_RE.search(re.sub(r"secrets?", "", name)) for name in names)
    return not source or decides and len(set(names)) > 1 or any(
        _ACCESS_RE.search(line) or decides and _DECISION_RE.search(line) for line in changed)


def login_change(paths: list[str], changed: list[str]) -> str:
    """Why this is a credential or a change of who gets in, or "". For the funds path.

    Source code needs the Owner when the changed lines are about access, change a decision in a
    file named after it, or move such a file ("secret" alone also names ordinary features).
    """
    if plain_names(paths) or paths and all(_PAGE_RE.search(p) or p.startswith("docs/") for p in paths):
        return ""
    source = bool(paths) and all(SOURCE_EXT_RE.search(p) for p in paths)
    lines = [_PLAIN_SECRETS_RE.sub("", line) for line in changed] if source else changed
    if not all(DOC_EXT_RE.search(p) for p in paths) and any(SECRETS_IAM_DIFF_RE.search(ln) for ln in lines):
        return "diff touches secrets/IAM/OIDC in"
    return "touches secrets/IAM/auth path" if _about_access(paths, changed, source) else ""


_KEY_FILE_RE = re.compile(
    r"(?:^|/)\.env(?:[._-](?!(?:example|sample|template)$).*)?$|\.(?:pem|key|p12|pfx|jks|keystore)$", re.I)
# The rules of the secret scan name what they search for, for example an identity pool. They grant nothing.
_SCAN_RULES_RE = re.compile(r"(?:^|/)\.gitleaks\.toml$")
_SCRIPT_RE = re.compile(r"\.(?:sh|bash|ps1|go|rs|rb|php|sql|c|cc|cpp|h|m|mm)$", re.I)


def grants_access(paths: list[str], added: list[str], status: str = "") -> str:
    """Why this file is a credential or gives new cloud access, or "". For every repository."""
    if status == "removed":
        return ""
    if any(_KEY_FILE_RE.search(p) for p in paths):
        return "adds or changes the key file"
    if plain_names(paths) or paths and all(TEST_PATH_RE.search(p) or p.startswith("docs/") for p in paths):
        return ""
    scan_rules = bool(paths) and all(_SCAN_RULES_RE.search(p) for p in paths)
    if not scan_rules and any(IAM_DIFF_RE.search(line) for line in added):
        return "grants cloud access in"
    code = all(rx.search(p) for p in paths for rx in [SOURCE_EXT_RE if SOURCE_EXT_RE.search(p) else _SCRIPT_RE])
    if not code and any(SECRETS_IAM_PATH_RE.search(_norm_path(p)) for p in paths):
        return "changes the permission or credential file"
    return ""


def owner_rules(pol: dict, path: str) -> list[str]:
    """The `owner_approval_paths` that count for this file.

    A folder of workflows or governance files says what kind of file it is, not what a change to
    it does, and the rules for that kind decide. A file named by itself always needs the Owner.
    """
    rules = _rules(pol, "_owner_approval_paths")
    if WORKFLOW_PATH_RE.match(path) or path.startswith((".github/governance/", "governance/")):
        return [rule for rule in rules if rule == path]
    return rules


def _stricter(pol: dict, path: str) -> bool:
    """True when the repository itself reserves this file for the Owner."""
    return any(_matches_rule(path, rule) for rule in
               (*_rules(pol, "red_paths"), *_rules(pol, "owner_paths"), *owner_rules(pol, path)))


def _edited_workflow(file: dict, base_text, head_text) -> str:
    """The path of a workflow edited in place whose two versions are known and differ, else ""."""
    path = str(file.get("filename") or "")
    known = isinstance(base_text, str) and isinstance(head_text, str) and base_text != head_text
    edited = file.get("status") == "modified" and not file.get("previous_filename")
    return path if known and edited and WORKFLOW_PATH_RE.match(path) else ""


_PIN_RE = re.compile(r"""^(\s*(?:-\s+)?['"]?uses['"]?\s*:\s*['"]?)([\w.-]+/[\w.-]+)((?:/[^\s@#'"]+)?)@([0-9a-f]{40})\b""")
_REF_RE = re.compile(r"""^(\s*\w*ref\s*:\s*['"]?)([0-9a-f]{40})\b""")
_INERT_RE = re.compile(r"^(\s*(?:-\s+)?(?:timeout-minutes|retention-days|description)\s*:)")
_CRON_RE = re.compile(r"^(\s*-\s+cron\s*:)")


def _skeleton(text: str, *, keep_cron: bool) -> tuple[list[str], set[tuple[str, str]], set[str]]:
    """The workflow without comments, pinned commits, limits, descriptions and start times."""
    lines, pins, refs = [], set(), set()
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if match := _PIN_RE.match(line):
            pins.add((match[2], match[4]))
            line = "".join(match.group(1, 2, 3))
        elif match := _REF_RE.match(line):
            refs.add(match[2])
            line = match[1]
        elif match := _INERT_RE.match(line) or (None if keep_cron else _CRON_RE.match(line)):
            line = match[1]
        lines.append(line.rstrip())
    return lines, pins, refs


def routine_pin(repo: str, pol: dict, file: dict, base_text, head_text, *, trusted, verify_fn) -> tuple[bool, bool]:
    """(routine, has pins): the workflow stays the same apart from verified pins of trusted actions and
    settings that change nothing it does, such as a time limit or a start time.

    A start time counts on the funds path. Autoland always passes verify_fn; the monthly re-audit
    repeats the rules without it.
    """
    path = _edited_workflow(file, base_text, head_text)
    if (
        pol.get("auto_pins", True) is not True or not path or _stricter(pol, path)
    ):
        return False, False
    funds = is_funds_path_repo(repo, pol)
    before, old_pins, old_refs = _skeleton(base_text, keep_cron=funds)
    after, new_pins, new_refs = _skeleton(head_text, keep_cron=funds)
    pins = sorted(new_pins - old_pins)
    # A ref that is passed along must be one of the verified commits.
    if before != after or not new_refs - old_refs <= {sha for action, sha in new_pins if is_trusted_action(action, trusted)}:
        return False, False
    if not all(is_trusted_action(action, trusted) for action, _ in pins):
        return False, False
    return not pins or verify_fn is None or bool(verify_fn(pins)[0]), bool(pins)


def _json_object(text):
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return data if isinstance(data, dict) and all(isinstance(v, dict) for v in data.values()) else None


def _moves_money_or_deploys(repo: str, settings: dict, old: dict, new: dict) -> bool:
    """True when a timer changes that starts a deployment, or a money workflow on the funds path."""
    moved = [name for name in old.keys() | new.keys() if old.get(name) != new.get(name)]
    if is_funds_path_repo(repo, settings) and any(money_workflow(name) for name in moved):
        return True
    return any(DEPLOY_WORKFLOW_PATH_RE.match(f".github/workflows/{name}") for name in moved if name in new)


def routine_overrides(file: dict, base_text, head_text) -> bool:
    """True when the central settings only gain or lose timers, or gain watches.

    A timer starts a workflow that is already on the default branch. It needs the Owner when that
    workflow deploys, or moves money on the funds path. Removing a watch loosens a rule.
    """
    base, head = _json_object(base_text), _json_object(head_text)
    if file.get("status") != "modified" or file.get("previous_filename") or base is None or head is None:
        return False
    for repo in base.keys() | head.keys():
        old, new = base.get(repo, {}), head.get(repo, {})
        if {k: v for k, v in old.items() if k not in ("timers", "run_watch")} != {
                k: v for k, v in new.items() if k not in ("timers", "run_watch")}:
            return False
        timers, watches = ([side.get(key, {}) for side in (old, new)] for key in ("timers", "run_watch"))
        if not all(isinstance(side, dict) for side in (*timers, *watches)):
            return False
        if any(watches[1].get(name) != watch for name, watch in watches[0].items()):
            return False
        if _moves_money_or_deploys(repo, new, *timers):
            return False
    return True


def routine_change(repo: str, pol: dict, file: dict, base_text, head_text, *, trusted, verify_fn, overrides_path=""):
    """(reason, category) when a workflow or settings change has no effect the Owner decides on, else None."""
    name = str(file.get("filename") or "")
    if overrides_path and name == overrides_path:
        if routine_overrides(file, base_text, head_text):
            return f"only registers timers or watches in `{name}`", "timers"
        return None
    routine, pins = routine_pin(repo, pol, file, base_text, head_text, trusted=trusted, verify_fn=verify_fn)
    if routine and pins:
        return f"SHA-only pin bump of trusted action(s) in `{name}`", "trusted_action_sha_pin"
    if routine:
        return f"only changes limits, times or notes in `{name}`", "workflow_routine"
    return None


def goes_live(pol: dict, files) -> bool:
    """True when merging deploys what this change touches (or nobody said what that is) and nothing undoes a bad release."""
    if not pol.get("merge_deploys") or pol.get("auto_rollback") is True:
        return False
    rules = _rules(pol, "deploy_paths")
    if not rules or not isinstance(files, list) or not files:
        return True
    paths = [str(f.get(key) or "") for f in files for key in ("filename", "previous_filename")]
    return any(path and (any(_matches_rule(path, rule) for rule in rules) or DEPLOY_PATH_RE.search(_norm_path(path)))
               for path in paths)


def deletes_data(paths: list[str], added: list[str]) -> bool:
    """True when new non-test lines drop tables or columns, or empty a table."""
    if paths and all(TEST_PATH_RE.search(p) for p in paths):
        return False
    text = "\n".join(added)
    if any(SQL_FILE_RE.search(p) for p in paths):
        return any(rule.search(text) for rule in (DROP_RE, DELETE_ALL_SQL_RE, TRUNCATE_SQL_RE))
    return bool(DROP_RE.search(text) or DELETE_ALL_RE.search(text))
