"""Judge a change by its effect, with the same rules in every repository.

The Owner decides what moves real money, gives new access, deletes data, loosens a rule, or goes
live without a way back. Everything else merges once its checks pass. These rules find the
workflow, settings and naming changes that do none of that:

- A workflow change that only moves trusted actions to verified commits is routine, also in a
  deploy workflow. The pinned repository already approved that commit through its own rules.
- An edited unprivileged workflow is routine when it gains no access, loses no condition and
  checks no less than before. Privileged and deploy workflows still need the Owner.
- A change of the central settings that only registers timers or watches is routine.
- A picture, document or test is not a credential because of its name.

A repository can be stricter (`auto_pins: false`, `auto_workflows: false`, `red_paths`,
`owner_paths`, a workflow named in `owner_approval_paths`). `auto_code_paths` (source files that
may contain login code) and `deploy_paths` (what `merge_deploys` publishes) state facts about one
repository; adding them is a loosening and needs the Owner.
"""
from __future__ import annotations

from collections import Counter
import json
import os
import re

from gates.policy_layers import merge_layers
from gates.tier_patterns import (
    APPROVAL_PATH_RE,
    _PRIVILEGED_WORKFLOW_RES, _USES_RE, DEPLOY_PATH_RE, DEPLOY_WORKFLOW_PATH_RE, DOC_EXT_RE,
    MONEY_TRADING_DIFF_RE, SAFE_BINARY_EXTS, SAFETY_BYPASS_RE, SECRETS_IAM_DIFF_RE, SECRETS_IAM_PATH_RE, TEST_PATH_RE, WORKFLOW_PATH_RE, _matches_rule,
    _norm_path, is_deploy_workflow_content, is_funds_path_repo, is_trusted_action, privileged_workflow_reason,
)

# Settings the re-audit needs: the exceptions, the protected paths, and what marks a funds-path repository.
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


def is_test_source(paths: list[str]) -> bool:
    """True when every path is the source of a test. Test data such as frozen results is not."""
    return bool(paths) and all(TEST_PATH_RE.search(p) and SOURCE_EXT_RE.search(p) for p in paths)


def approval_file(paths: list[str], auto_code: bool) -> bool:
    """True when this may be an approval or a frozen decision, and not a screen or test about one."""
    return not auto_code and not is_test_source(paths) and any(
        APPROVAL_PATH_RE.search(_norm_path(p)) or APPROVAL_PATH_RE.search(p) for p in paths)


def money_change(changed: list[str], auto_code: bool) -> bool:
    """True when a changed line names a live switch, a trading limit or a risk tier."""
    return not auto_code and any(MONEY_TRADING_DIFF_RE.search(line) for line in changed)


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
_STYLE_RE = re.compile(r"\.(?:css|less|scss|wxss)$", re.I)


def credential_change(paths: list[str], changed: list[str]) -> tuple[str, bool]:
    """Return (reason, is_diff) when this file is a credential or access change, else ("", False).

    Diff-based IAM/secret/OIDC matches take precedence over path matches so `auto_code_paths`
    can never downgrade them. Source code needs the Owner when the changed lines are about access,
    change a decision in a file named after it, or move such a file ("secret" alone also names
    ordinary features).
    """
    if plain_names(paths) or paths and all(_STYLE_RE.search(p) for p in paths):
        return "", False
    source = bool(paths) and all(SOURCE_EXT_RE.search(p) for p in paths)
    lines = [_PLAIN_SECRETS_RE.sub("", line) for line in changed] if source else changed
    if not all(DOC_EXT_RE.search(p) for p in paths) and any(SECRETS_IAM_DIFF_RE.search(ln) for ln in lines):
        return "diff touches secrets/IAM/OIDC in", True
    names = [_norm_path(p) for p in paths]
    if any(SECRETS_IAM_PATH_RE.search(name) for name in names):
        decides = any(SECRETS_IAM_PATH_RE.search(re.sub(r"secrets?", "", name)) for name in names)
        if not source or decides and len(set(names)) > 1 or any(_ACCESS_RE.search(line) or decides and _DECISION_RE.search(line) for line in changed):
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


# Lines that make a check run less often, or let it fail without notice.
_FILTER_RE = re.compile(r"^\s*(?:-\s+)?['\"]?(?:if|paths|paths-ignore|branches-ignore)['\"]?\s*:")
_IGNORED_FAILURE_RE = re.compile(r"\|\|\s*(?:true|:|exit\s+0)(?=\W|$)|\bset\s+\+e\b")
# Triggers and commands that check something: losing one needs the Owner.
_CHECK_RE = re.compile(
    r"^\s*(?:-\s+)?['\"]?(pull_request|merge_group|schedule)\b|"
    r"\b(pytest|unittest|(?:npm|pnpm|yarn)(?:\s+run)?\s+(?:test|lint|build)\b[\w:-]*|node\s+--(?:test|check)|vitest|jest|"
    r"playwright\s+test|gradlew?|xcodebuild|mvnw?|ruff|mypy|pyright|flake8|eslint|tsc|shellcheck|actionlint|"
    r"gitleaks|pip-audit|npm\s+audit|bash\s+-n|compileall|[\w./-]*(?:tests?|check|verify|validate|lint|scan|audit)"
    r"[\w-]*\.(?:sh|py|m?js|cjs))\b", re.I)


def _checks(text: str) -> Counter:
    """How often each check, and each action, occurs in a workflow."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    found = Counter(" ".join((a or b).lower().split()) for line in lines for a, b in _CHECK_RE.findall(line))
    found.update(ref.split("@", 1)[0].lower() for line in lines for ref in _USES_RE.findall(line))
    return found


def _count(text: str, patterns) -> Counter:
    lines = (re.sub(r"\s+#.*$", "", line) for line in text.splitlines() if not line.lstrip().startswith("#"))
    return Counter(" ".join(line.split()) for line in lines if any(rx.search(line) for rx in patterns))


def _blocks(text: str, pattern) -> Counter:
    """Each condition with the lines below it, because an `if` or a branch list can span several lines."""
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    found = Counter()
    for i, line in enumerate(lines):
        if not pattern.search(line):
            continue
        depth, block = len(line) - len(line.lstrip()), [line.strip()]
        for below in lines[i + 1:]:
            indent = len(below) - len(below.lstrip())
            if indent < depth or indent == depth and not below.lstrip().startswith("- ") or line.lstrip().startswith("- ") and indent <= depth + 2:
                break
            block.append(below.strip())
        found["\n".join(block)] += 1
    return found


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


def routine_workflow(pol: dict, file: dict, base_text, head_text) -> bool:
    """True when an edited unprivileged workflow can do no more than before and checks no less."""
    path = _edited_workflow(file, base_text, head_text)
    if (
        pol.get("auto_workflows", True) is not True
        or not path or DEPLOY_WORKFLOW_PATH_RE.match(path) or _stricter(pol, path)
        or any(is_deploy_workflow_content(text) or privileged_workflow_reason(text) for text in (base_text, head_text))
    ):
        return False
    grants = (*_GRANT_RES, SAFETY_BYPASS_RE, _IGNORED_FAILURE_RE, MONEY_TRADING_DIFF_RE)
    return not (
        _count(head_text, grants) - _count(base_text, grants)
        or _blocks(base_text, _GUARD_RE) - _blocks(head_text, _GUARD_RE)
        or _blocks(head_text, _FILTER_RE) - _blocks(base_text, _FILTER_RE)
        or _checks(base_text) - _checks(head_text)
    )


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
        pol.get("auto_pins", True) is not True or not path
        or any(_matches_rule(path, rule) for key in ("red_paths", "owner_paths") for rule in _rules(pol, key))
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


def routine_overrides(file: dict, base_text, head_text) -> bool:
    """True when the central settings only gain or lose timers, or gain watches.

    A timer starts a workflow that is already on the default branch. It needs the Owner when that
    workflow deploys or its repository is on the funds path. Removing a watch loosens a rule.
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
        if timers[0] != timers[1] and is_funds_path_repo(repo, new):
            return False
        if any(DEPLOY_WORKFLOW_PATH_RE.match(f".github/workflows/{name}")
               for name, timer in timers[1].items() if timers[0].get(name) != timer):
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
    if routine_workflow(pol, file, base_text, head_text):
        return f"workflow edit without new access in `{name}`", "workflow_routine"
    return None


def goes_live(pol: dict, files) -> bool:
    """True when merging deploys, and the change touches what gets deployed or nobody said what that is."""
    if not pol.get("merge_deploys"):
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
    delete_all = DELETE_ALL_SQL_RE if any(SQL_FILE_RE.search(p) for p in paths) else DELETE_ALL_RE
    return bool(DROP_RE.search(text) or delete_all.search(text))


def untrusted_uses(text: str, trusted) -> bool:
    """True when a workflow uses an action outside the trusted list."""
    refs = [ref.split("@", 1)[0].split("/", 2)[:2] for ref in _USES_RE.findall(text)
            if not ref.startswith(("./", "docker://")) and "@" in ref]
    return any(len(parts) == 2 and not is_trusted_action("/".join(parts), trusted) for parts in refs)
