"""Decide from its two versions whether a workflow change needs the Owner.

The same rules apply in every repository. A workflow change needs the Owner when the workflow

- gains access: a secret, an environment, a write permission, a runner of our own, code of a
  third party, or a trigger that starts unreviewed code with the access it already has. A workflow
  that already held a secret or an environment may exchange one own runner for another;
- loses a guard: its environment, its permission limit, or a condition on who or which branch
  may start it while it holds access;
- checks pull requests less than before;
- deploys on the funds path, or runs a job there that is named after orders or money.

Every other edit merges once the checks pass, also in a workflow that already holds access:
that code could be changed in the scripts it calls as well.
"""
from __future__ import annotations

from collections import Counter
import re

from gates.tier_patterns import (
    _USES_RE, DEPLOY_WORKFLOW_PATH_RE, FUNDS_PATH_RE, SAFETY_BYPASS_RE, _norm_path, is_deploy_workflow_content,
    is_trusted_action, privileged_workflow_reason,
)

_SECRET_RE = re.compile(r"\bsecrets\b(?:\s*\.\s*(\w+)|\s*\[\s*['\"](\w+)['\"]\s*\])?")
_SECRET_KEY_RE = re.compile(r"^\s*['\"]?secrets['\"]?\s*:\s*$")
# The title of a step or job. The word "secrets" in it uses none.
_PLAIN_NAME_RE = re.compile(r"^\s*(?:-\s+)?name\s*:(?!.*\$\{\{)\s*[\w'\"]")
_WRITE_RE = re.compile(r"(?:^|[\s{,])['\"]?([a-z-]+)['\"]?\s*:\s*['\"]?write\b|\b(write-all)\b")
_ENVIRONMENT_RE = re.compile(r"(?:^|[\s{,])['\"]?environment['\"]?\s*:\s*(.*)$")
_RUNNER_RE = re.compile(r"(?:^|[\s{,])['\"]?runs-on['\"]?\s*:\s*(.*)$")
_HOSTED_RE = re.compile(r"['\"]?(?:ubuntu|windows|macos)-[\w.-]+['\"]?")
_SOURCE_RE = re.compile(r"^\s*(?:-\s+)?['\"]?repository['\"]?\s*:\s*['\"]?([\w.-]+/[\w.-]+)")
# Triggers that start a workflow from a branch or by an outsider, before anything was merged.
_UNREVIEWED_RE = re.compile(
    r"(?:^\s*(?:-\s+)?|^\s*['\"]?on['\"]?\s*:.*[\s\[{,])['\"]?"
    r"(pull_request_target|pull_request|push|workflow_run|issue_comment|issues|discussion\w*|repository_dispatch|"
    r"fork|watch|create)\b(?!\s*[-/.])", re.M)
_OUTSIDE = {"pull_request_target", "workflow_run", "issue_comment", "issues"}
_WHO_RE = re.compile(
    r"github\.(?:ref\w*|head_ref|base_ref|actor\w*|triggering_actor|event\.(?:[\w.]*\.)?(?:repo|user|sender|head_branch|"
    r"head_repository|author_association|default_branch)[\w.]*)\s*[!=]=\s*(?:'[^']*'|[\w.]+)")
_PERMISSIONS_RE = re.compile(r"^['\"]?permissions['\"]?\s*:", re.M)

_PR_CHECK_RE = re.compile(r"^\s*(?:-\s+)?['\"]?(?:pull_request|merge_group)\b|^['\"]?on['\"]?\s*:.*\b(?:pull_request|merge_group)\b", re.M)
_SCHEDULE_RE = re.compile(r"^\s*['\"]?schedule['\"]?\s*:", re.M)
_FILTER_RE = re.compile(r"^\s*(?:-\s+)?['\"]?(?:if|paths|paths-ignore|branches-ignore)['\"]?\s*:")
_BRANCHES_RE = re.compile(r"^\s*['\"]?branches['\"]?\s*:")
_IGNORED_FAILURE_RE = re.compile(r"\|\|\s*(?:true|:|exit\s+0)(?=\W|$)|\bset\s+\+e\b")
_CHECK_RE = re.compile(
    r"^\s*(?:-\s+)?['\"]?(pull_request|merge_group)\b|"
    r"\b(pytest|unittest|(?:npm|pnpm|yarn)(?:\s+run)?\s+(?:test|lint|build)\b[\w:-]*|node\s+--(?:test|check)|vitest|jest|"
    r"playwright\s+test|gradlew?|xcodebuild|mvnw?|ruff|mypy|pyright|flake8|eslint|tsc|shellcheck|actionlint|"
    r"gitleaks|pip-audit|npm\s+audit|bash\s+-n|compileall|[\w./-]*(?:tests?|check|verify|validate|lint|scan|audit)"
    r"[\w-]*\.(?:sh|py|m?js|cjs))\b", re.I)
# Jobs that only look at what runs, by name.
_WATCHES_RE = re.compile(r"heartbeat|watch|guard|health|diagnos|inspect|probe|read-?only|monitor", re.I)
# Actions that only prepare a job. Any other action in a check may be the check.
_SETUP_RE = re.compile(r"/(?:checkout|cache|setup-[\w-]+|(?:up|down)load-artifact)(?:/|$)", re.I)


def _lines(text: str) -> list[str]:
    """The lines of a workflow without comments."""
    return [re.sub(r"\s+#.*$", "", line) for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def _values(lines: list[str], pattern) -> set[str]:
    """The values of a key, in the same line or in the lines below it."""
    found = set()
    for i, line in enumerate(lines):
        if not (match := pattern.search(line)):
            continue
        value = match[1].strip()
        if not value:
            depth = len(line) - len(line.lstrip())
            below = []
            for other in lines[i + 1:]:
                if len(other) - len(other.lstrip()) <= depth:
                    break
                below.append(other.strip())
            value = " ".join(text for text in below if not text.startswith(("url:", "'url'", '"url"')))
            value = re.sub(r"^name\s*:\s*", "", value)
        found.add(value.strip("'\" "))
    return found


def _secrets(lines: list[str]) -> set[str]:
    names = {match[1] or match[2] or "every secret" for line in lines if not _SECRET_KEY_RE.match(line)
             for match in _SECRET_RE.finditer(line) if match[1] or match[2] or not _PLAIN_NAME_RE.match(line)}
    return names - {"GITHUB_TOKEN"}


def _access(text: str) -> dict[str, set[str]]:
    """What a workflow can use, by kind."""
    lines = _lines(text)
    return {
        "secret": _secrets(lines),
        "write permission": {a or b for line in lines for a, b in _WRITE_RE.findall(line)},
        "environment": _values(lines, _ENVIRONMENT_RE),
        "own runner": {value for value in _values(lines, _RUNNER_RE) if not _HOSTED_RE.fullmatch(value)},
    }


def _blocks(lines: list[str], pattern) -> Counter:
    """Each condition with the lines below it, because an `if` or a branch list can span several lines."""
    found = Counter()
    for i, line in enumerate(lines):
        if not pattern.search(line):
            continue
        depth, block = len(line) - len(line.lstrip()), [line.strip()]
        for below in lines[i + 1:]:
            indent = len(below) - len(below.lstrip())
            if (indent < depth or indent == depth and not below.lstrip().startswith("- ")
                    or line.lstrip().startswith("- ") and indent <= depth + 2):
                break
            block.append(below.strip())
        found["\n".join(block)] += 1
    return found


def _actions(lines: list[str]) -> set[tuple[str, str]]:
    return {(ref.rpartition("@")[0], ref.rpartition("@")[2]) if "@" in ref else (ref, "")
            for line in lines for ref in _USES_RE.findall(line) if not ref.startswith("./")}


def _foreign_code(base: list[str], head: list[str], trusted, verify_fn) -> str:
    """Why new code of somebody else would run, or ""."""
    before, after = _actions(base), _actions(head)
    known = {name.lower() for name, _ in before}
    pins = []
    for name, version in sorted(after - before):
        if name.startswith("docker://"):
            if name.lower() not in known or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", version):
                return f"runs the image `{name}`"
            continue
        repo = "/".join(name.split("/")[:2])
        if not re.fullmatch(r"[0-9a-f]{40}", version):
            return f"uses `{name}` without a fixed commit"
        if not is_trusted_action(repo, trusted) and name.lower() not in known:
            return f"uses the new third-party action `{name}`"
        pins.append((repo, version))
    sources = [{match[1].lower() for line in lines if (match := _SOURCE_RE.match(line))} for lines in (base, head)]
    for repo in sorted(sources[1] - sources[0]):
        if not is_trusted_action(repo, trusted):
            return f"checks out code of `{repo}`"
    if pins and verify_fn is not None:
        ok, why = verify_fn(pins)
        if not ok:
            return f"pins a commit that could not be verified ({why})"
    return ""


def _checks(lines: list[str]) -> Counter:
    """How often each check, and each action that is more than a preparation, occurs."""
    found = Counter(" ".join((a or b).lower().split()) for line in lines for a, b in _CHECK_RE.findall(line))
    found.update(name.lower() for line in lines for name in (ref.split("@", 1)[0] for ref in _USES_RE.findall(line))
                 if not _SETUP_RE.search(name))
    return found


def money_workflow(path: str) -> bool:
    """True when a workflow of a funds-path repository deploys, or is named after orders or money."""
    name = path.rsplit("/", 1)[-1]
    return bool(DEPLOY_WORKFLOW_PATH_RE.match(f".github/workflows/{name}")) or not _WATCHES_RE.search(name) and bool(
        FUNDS_PATH_RE.search(_norm_path(name)) or "pilot" in name.lower())


def checks_less(base_text: str, head_text: str) -> str:
    """Why a workflow that checks pull requests now checks less, or ""."""
    if not _PR_CHECK_RE.search(base_text):
        return ""
    if not _PR_CHECK_RE.search(head_text):
        return "no longer checks pull requests"
    base, head = _lines(base_text), _lines(head_text)
    if lost := _checks(base) - _checks(head):
        return f"no longer runs `{sorted(lost)[0]}`"
    if _blocks(head, _FILTER_RE) - _blocks(base, _FILTER_RE):
        return "runs a check under a new condition"
    for pattern in (_IGNORED_FAILURE_RE, SAFETY_BYPASS_RE):
        if sum(bool(pattern.search(line)) for line in head) > sum(bool(pattern.search(line)) for line in base):
            return "ignores a failed check"
    return ""


def _loses_guard(base_text: str, head_text: str, before: dict, after: dict) -> str:
    if _PERMISSIONS_RE.search(base_text) and not _PERMISSIONS_RE.search(head_text):
        return "loses its permission limit"
    held = any(after.values())
    if not held:
        return ""
    if lost := before["environment"] - after["environment"]:
        return f"leaves the environment `{sorted(lost)[0]}`"
    base, head = _lines(base_text), _lines(head_text)
    if _blocks(base, _BRANCHES_RE) - _blocks(head, _BRANCHES_RE) and "push" in _UNREVIEWED_RE.findall("\n".join(head)):
        return "may start from other branches"
    who = [Counter(" ".join(atom.split()) for line in lines for atom in _WHO_RE.findall(line)) for lines in (base, head)]
    outside = _OUTSIDE & set(_UNREVIEWED_RE.findall("\n".join(head)))
    if set(who[0]) - set(who[1]) or outside and who[0] - who[1]:
        return "loses a condition on who or what may start it"
    return ""


def _deleted(name: str, base_text, funds: bool) -> tuple[str, str] | None:
    if not isinstance(base_text, str):
        return f"uncertain classification: unable to read the deleted workflow `{name}`", "uncertain"
    if _PR_CHECK_RE.search(base_text) or funds and _SCHEDULE_RE.search(base_text):
        return f"deletes the check `{name}`", "rule_loosening"
    return None


def _on_funds_path(paths: list[str], texts) -> tuple[str, str] | None:
    if any(DEPLOY_WORKFLOW_PATH_RE.match(path) for path in paths) or any(is_deploy_workflow_content(text) for text in texts):
        return f"changes the deploy workflow `{paths[0]}` of a funds-path repository", "production_deploy"
    if any(money_workflow(path) for path in paths):
        return f"changes the money workflow `{paths[0]}`", "money_trading"
    return None


def _moved_runner(before: dict, after: dict) -> bool:
    """True when own runners were only exchanged in a workflow that was trusted with credentials before."""
    old, new = before["own runner"], after["own runner"]
    return len(new - old) <= len(old - new) and bool(before["secret"] or before["environment"])


def _gains(before: dict, after: dict, base_text: str, head_text: str) -> str:
    for kind in after:
        if kind == "own runner" and _moved_runner(before, after):
            continue
        if gained := after[kind] - before[kind]:
            return f"gains the {kind} `{sorted(gained)[0][:60]}`"
    if any(after.values()):
        started = [set(_UNREVIEWED_RE.findall("\n".join(_lines(text)))) for text in (base_text, head_text)]
        if gained := started[1] - started[0]:
            return f"holds access and now also starts on `{sorted(gained)[0]}`"
    return ""


def _edited(base_text: str, head_text: str, *, funds: bool, trusted, verify_fn) -> tuple[str, str] | None:
    """(what the workflow does now, category) for an edit that needs the Owner."""
    before, after = _access(base_text), _access(head_text)
    if why := _gains(before, after, base_text, head_text):
        return why, "workflow_edit"
    if why := _foreign_code(_lines(base_text), _lines(head_text), trusted, verify_fn):
        return why, "workflow_untrusted_pin"
    if why := _loses_guard(base_text, head_text, before, after) or checks_less(base_text, head_text):
        return why, "rule_loosening"
    if funds and len(_SCHEDULE_RE.findall(base_text)) > len(_SCHEDULE_RE.findall(head_text)):
        return "no longer starts by itself", "rule_loosening"
    return None


def workflow_reason(file: dict, base_text, head_text, *, funds: bool, trusted, verify_fn) -> tuple[str, str] | None:
    """(reason, category) when this workflow change needs the Owner, else None."""
    paths = [str(file[key]) for key in ("filename", "previous_filename") if file.get(key)]
    status, name = file.get("status"), paths[0]
    if status == "removed":
        return _deleted(name, base_text, funds)
    if not isinstance(head_text, str) or status != "added" and not isinstance(base_text, str):
        return f"uncertain classification: unable to read workflow `{name}`", "uncertain"
    if funds and (found := _on_funds_path(paths, (base_text, head_text))):
        return found
    if status == "added":
        why = privileged_workflow_reason(head_text) or _foreign_code([], _lines(head_text), trusted, None)
        return (f"adds privileged workflow `{name}` ({why})", "workflow_edit") if why else None
    if base_text == head_text and file.get("changes", file.get("additions")):
        return f"uncertain classification: the versions of workflow `{name}` do not show its change", "uncertain"
    found = _edited(base_text, head_text, funds=funds, trusted=trusted, verify_fn=verify_fn)
    return (f"workflow `{name}` {found[0]}", found[1]) if found else None
