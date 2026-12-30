"""Inspect what a browser is told to do in a cloud console.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from cloud_names import validate_resource_name, validate_secret_name
from secret_echo import requests_secret_echo

CLOUD_CONSOLE_RE = re.compile(
    r"(?:https?://)?(?<![A-Za-z0-9.-])"
    r"(?:console\.cloud\.google\.com|dash\.cloudflare\.com|portal\.azure\.com|"
    r"github\.com/organizations/[^/\s]+/settings/apps|"
    r"github\.com/(?:organizations/[^/\s]+|[^/\s]+/[^/\s]+)/settings/(?:secrets|environments)|"
    r"github\.com/settings/personal-access-tokens)\b",
    re.IGNORECASE,
)
GITHUB_APP_URL_RE = re.compile(r"github\.com/(?:organizations/[^/\s]+/settings/apps|settings/apps)\b", re.IGNORECASE)
TOKEN_CONSOLE_URL_RE = re.compile(
    r"(?:github\.com/settings/personal-access-tokens|dash\.cloudflare\.com/profile/api-tokens)\b",
    re.IGNORECASE,
)
GITHUB_APP_NAME_ASSIGN_RE = re.compile(
    r"(?:github\s+app\s+name|app\s+display\s+name|display\s+name)\s*[:=]\s*"
    r"(?:`([^`\n]{1,64})`|\"([^\"\n]{1,64})\"|'([^'\n]{1,64})'|([^\n,;.`\"']{1,64}))",
    re.IGNORECASE,
)
TOKEN_NAME_ASSIGN_RE = re.compile(
    r"(?:token\s+name)\s*[:=]\s*`?([A-Za-z0-9][A-Za-z0-9_.-]{1,60})`?",
    re.IGNORECASE,
)
SHARED_GITHUB_APP_DISPLAY_RE = re.compile(r"^AgentOps - [A-Z][A-Za-z0-9 ]{1,22}[A-Za-z0-9]$")
SINGLE_GITHUB_APP_DISPLAY_RE = re.compile(r"^[A-Z][A-Za-z0-9]{1,11} - [A-Z][A-Za-z0-9 ]{1,22}[A-Za-z0-9]$")
SHARED_APP_SCOPE_RE = re.compile(r"\b(?:any\s+account|shared\s+app|two\s+or\s+more\s+accounts)\b", re.IGNORECASE)
OVERBROAD_SCOPE_RE = re.compile(
    r"(?:select\s+['\"`]?all\s+accounts['\"`]?|grant\s+['\"`]?(?:admin:|delete_repo))",
    re.IGNORECASE,
)
BROWSER_INFRA_CREATE_RE = re.compile(
    r"(?:"
    r"\b(?:create|new)\s+(?:a\s+)?(?:new\s+)?(?:gcp|google\s+cloud)?\s*project\b"
    r"|cloud-resource-manager.*create"
    r"|\bcreate\s+(?:a\s+)?(?:new\s+)?(?:cloudflare\s+)?"
    r"(?:worker|d1(?:\s+database)?|kv(?:\s+namespace)?|r2(?:\s+bucket)?|"
    r"pages(?:\s+project)?|resource\s+group)\b"
    r"|\u65b0\u5efa\s*(?:gcp|google\s*cloud)?\s*\u9879\u76ee"
    r")",
    re.IGNORECASE,
)
UPPER_SNAKE_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
BROWSER_NAME_ASSIGN_RE = re.compile(
    r"(?P<label>"
    r"(?:(?:oauth\s+client|client|token|project|env(?:ironment)?\s+(?:secret|variable|var)|"
    r"secret|variable|env(?:ironment)?)\s+)?(?<![A-Za-z])name\s*(?:\([^)]*\))?"
    r")\s*[:=]\s*`?(?P<value>[A-Za-z0-9][A-Za-z0-9_.-]{1,60})`?",
    re.IGNORECASE,
)
EXPLICIT_RESOURCE_NAME_LABEL_RE = re.compile(
    r"^(?:oauth\s+client|client|token|project)\s+name\b",
    re.IGNORECASE,
)
EXPLICIT_SECRET_NAME_LABEL_RE = re.compile(
    r"^(?:env(?:ironment)?\s+(?:secret|variable|var)|secret|variable|env(?:ironment)?)\s+name\b",
    re.IGNORECASE,
)
SECRET_VAR_CLAUSE_CONTEXT_RE = re.compile(
    r"(?:\b(?:add|set|create|update|enter|configure|define)\s+(?:an?\s+|the\s+)?"
    r"(?:(?:github|cloudflare|repository|repo|worker|action|actions|env(?:ironment)?)\s+)*"
    r"(?:secrets?|variables?|env\s+vars?)\b|"
    r"github\.com/(?:organizations/[^/\s]+|[^/\s]+/[^/\s]+)/settings/(?:secrets|environments)\b)",
    re.IGNORECASE,
)
RESOURCE_NOUN_BEFORE_NAME_RE = re.compile(
    r"\b(?:desktop\s+app|oauth\s+client|client|project|worker|bucket|database|namespace|service|token|app)\s+$",
    re.IGNORECASE,
)
GCP_URL_PROJECT_RE = re.compile(
    r"console\.cloud\.google\.com/[^\s\"'<>]*?[?&]project=([a-z0-9-]+)",
    re.IGNORECASE,
)
STOP_WORDS = frozenset({
    "app", "assistant", "cloud", "client", "console", "create", "data", "dev",
    "drive", "gcp", "google", "http", "https", "legal", "main", "oauth", "org",
    "prod", "project", "rclone", "repo", "scratch", "service", "staging", "sync",
    "test", "tool", "user", "users", "work", "workspace",
})


def _tokenize_slug(text: str) -> set[str]:
    split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", text)
    raw_tokens = re.findall(r"[a-z0-9]+", split_camel.lower())
    return {t for t in raw_tokens if len(t) >= 3 and t not in STOP_WORDS}


def _is_secret_or_var_name_assignment(prompt: str, match: re.Match[str]) -> bool:
    """Return True only when a browser Name assignment explicitly targets a secret/variable field."""
    label = match.group("label").strip()
    if EXPLICIT_RESOURCE_NAME_LABEL_RE.match(label):
        return False
    if EXPLICIT_SECRET_NAME_LABEL_RE.match(label):
        return True
    prefix = prompt[: match.start()]
    if RESOURCE_NOUN_BEFORE_NAME_RE.search(prefix):
        return False
    sentence_start = max(
        prefix.rfind("\n"),
        prefix.rfind(";"),
        prefix.rfind(". "),
        prefix.rfind("! "),
        prefix.rfind("? "),
    )
    sentence_prefix = prefix[sentence_start + 1 :] if sentence_start >= 0 else prefix
    return bool(SECRET_VAR_CLAUSE_CONTEXT_RE.search(sentence_prefix))


APPROVAL_TARGET_RE = re.compile(
    r"(?:\b(?:reuse|cleanup)-approved\s*[:=(]\s*`?([A-Za-z0-9._-]+)`?|"
    r"\b(?:user|explicitly)\s+approved\s+(?:reuse\s+of\s+|cleanup\s+of\s+|project\s+)`?([A-Za-z0-9._-]+)`?)",
    re.IGNORECASE,
)


def _project_is_explicitly_approved(prompt: str, proj_id: str) -> bool:
    """Return True only when an explicit target-bound approval matches proj_id exactly."""
    want = proj_id.lower()
    for match in APPROVAL_TARGET_RE.finditer(prompt):
        target = (match.group(1) or match.group(2) or "").strip().rstrip(".")
        if target.lower() == want:
            return True
    return False


def _workspace_matches_project(cwd_tokens: set[str], proj_tokens: set[str]) -> bool:
    """Require exact token match, or a specific (>=2 token) workspace subset of project tokens."""
    if not cwd_tokens or not proj_tokens:
        return False
    if cwd_tokens == proj_tokens:
        return True
    return len(cwd_tokens) >= 2 and cwd_tokens.issubset(proj_tokens)


def _resource_names(prompt: str) -> list[str]:
    """Check resource, client and token names; secrets and variables have their own rules."""
    violations: list[str] = []
    for match in BROWSER_NAME_ASSIGN_RE.finditer(prompt):
        candidate = match.group("value").strip().rstrip(".")
        if UPPER_SNAKE_SECRET_NAME_RE.match(candidate) and _is_secret_or_var_name_assignment(prompt, match):
            violations.extend(validate_secret_name(candidate))
        else:
            violations.extend(validate_resource_name(candidate, "browser"))
    return violations


def _github_app_name(app_name: str, prefixes: tuple[str, ...], shared: bool) -> list[str]:
    if len(app_name) > 34 or (prefixes and not app_name.startswith(prefixes)):
        return [f"invalid-github-app-name({app_name})"]
    if SHARED_GITHUB_APP_DISPLAY_RE.match(app_name):
        return []
    if shared:
        return [f"invalid-github-app-name({app_name}:shared-app-must-use-AgentOps-Role)"]
    if SINGLE_GITHUB_APP_DISPLAY_RE.match(app_name):
        return []
    return [f"invalid-github-app-name({app_name}:use-Owner-Role-display-name)"]


def _github_app_names(prompt: str) -> list[str]:
    """Check GitHub App display names: "AgentOps - <Role>" when shared, else "<Owner> - <Role>".

    CLOUD_NAMING_APP_PREFIXES (comma-separated) restricts the allowed prefixes.
    """
    env = os.environ.get("CLOUD_NAMING_APP_PREFIXES", "").split(",")
    prefixes = tuple(item.strip() for item in env if item.strip())
    shared = bool(SHARED_APP_SCOPE_RE.search(prompt))
    violations: list[str] = []
    for match in GITHUB_APP_NAME_ASSIGN_RE.finditer(prompt):
        app_name = next((group for group in match.groups() if group is not None), "").strip().rstrip(".")
        if app_name:
            violations.extend(_github_app_name(app_name, prefixes, shared))
    return violations


def _tokens(prompt: str) -> list[str]:
    names = [match.group(1).strip().rstrip(".") for match in TOKEN_NAME_ASSIGN_RE.finditer(prompt)]
    violations = [f"token-missing-access-suffix({name})" for name in names if not name.endswith(("-ro", "-rw"))]
    if OVERBROAD_SCOPE_RE.search(prompt):
        violations.append("overbroad-token-scope(use-least-privilege)")
    return violations


def _foreign_projects(prompt: str, cwd: str) -> list[str]:
    """Block Google Cloud projects that belong to another workspace (fail-closed)."""
    cwd_name = Path(cwd).name if cwd and cwd != "." else ""
    cwd_tokens = _tokenize_slug(cwd_name)
    violations: list[str] = []
    for proj_id in set(GCP_URL_PROJECT_RE.findall(prompt)):
        if _project_is_explicitly_approved(prompt, proj_id):
            continue
        if re.match(r"^gen-lang-client-\d+$", proj_id):
            violations.append(f"cross-project-coupling(auto-generated-project:{proj_id})")
        elif not cwd_tokens:
            violations.append(f"cross-project-coupling(unverified-workspace:{proj_id})")
        elif not _workspace_matches_project(cwd_tokens, _tokenize_slug(proj_id)):
            violations.append(f"cross-project-coupling(project:{proj_id}!=workspace:{cwd_name})")
    return violations


def inspect_browser_prompt(prompt: str, cwd: str) -> list[str]:
    """Inspect browser instructions that target cloud consoles or credentials."""
    if not prompt:
        return []
    violations: list[str] = []
    # Always checked, also in follow-up messages without an address.
    if requests_secret_echo(prompt):
        violations.append("no-browser-secret-echo(download-json-only)")
    if CLOUD_CONSOLE_RE.search(prompt):
        if BROWSER_INFRA_CREATE_RE.search(prompt):
            violations.append("no-browser-infra-create(use-cli-instead)")
        is_app = GITHUB_APP_URL_RE.search(prompt)
        violations.extend(_github_app_names(prompt) if is_app else _resource_names(prompt))
        if TOKEN_CONSOLE_URL_RE.search(prompt):
            violations.extend(_tokens(prompt))
        violations.extend(_foreign_projects(prompt, cwd))
    return sorted(set(violations))
