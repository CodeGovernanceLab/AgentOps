"""Naming rules for cloud resources, secrets and variables.
"""

from __future__ import annotations

import re

DATE_SUFFIX_RE = re.compile(r"(?:^|-)(?:20\d{6}|\d{6,8})$")
DATE_SEGMENT_RE = re.compile(r"(?:^|-)(?:20\d{6}|\d{6,8})(?:-|$)")
DYNAMIC_DATE_EXPR_RE = re.compile(
    r"(?:\$\([^)]*\bdate\b|`[^`]*\bdate\b|%[Yymd]|strftime|\$\{?(?:TODAY|DATE|NOW|TIMESTAMP|YYYYMMDD|YYMMDD)\b)",
    re.IGNORECASE,
)
VAR_INTERP_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})")
THROWAWAY_TOKEN_RE = re.compile(
    r"(?:^|-)(?:tmp|temp|scratch|adhoc|quick|junk|dummy)(?:-|$)",
    re.IGNORECASE,
)
VALID_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,46}[a-z0-9]$")
VALID_GCP_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
FORBIDDEN_GH_SECRET_ALIASES = frozenset({"TG_TOKEN", "CLAUDE_KEY", "GPT_TOKEN", "AI_API_KEY"})
GH_SECRET_NAMING_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|_)GITHUB_APP_"), "use-<PURPOSE>_APP_ID-or-<PURPOSE>_APP_PRIVATE_KEY"),
    (re.compile(r"^CF_"), "use-CLOUDFLARE_-prefix"),
    (re.compile(r"^TG_|^TELEGRAM_TOKEN$|_TELEGRAM_TOKEN$"), "use-TELEGRAM_BOT_TOKEN-or-TELEGRAM_CHAT_ID"),
    (re.compile(r"_WORKLOAD_IDENTITY_PROVIDER$|_GCP_WIF_PROVIDER$"), "use-<PURPOSE>_WIF_PROVIDER"),
    (re.compile(r"_WORKLOAD_IDENTITY_SERVICE_ACCOUNT$"), "use-<PURPOSE>_SERVICE_ACCOUNT"),
    (re.compile(r"^(?:CLAUDE|GPT|CHATGPT|OPENAI|ANTHROPIC|GEMINI)_(?:KEY|TOKEN)$|^(?:CLAUDE|GPT)_API_KEY$"), "use-canonical-AI-API-KEY"),
)


def _template_violations(name: str, kind: str) -> list[str]:
    """Check the fixed parts of a name that contains variables."""
    literal = VAR_INTERP_RE.sub("", name)
    violations = []
    bad_start = not name.startswith("$") and not re.match(r"^[a-z]", name)
    if bad_start or re.search(r"[^a-z0-9-]", literal) or "--" in literal:
        violations.append(f"invalid-cloud-slug({kind}:{name})")
    if THROWAWAY_TOKEN_RE.search(literal) or THROWAWAY_TOKEN_RE.search(name):
        violations.append(f"throwaway-name-forbidden({kind}:{name})")
    if DATE_SEGMENT_RE.search(literal) or DATE_SEGMENT_RE.search(name) or DATE_SUFFIX_RE.search(literal):
        violations.append(f"date-suffix-forbidden({kind}:{name})")
    return sorted(violations)


def validate_resource_name(name: str, kind: str) -> list[str]:
    """Return rule violation IDs for a cloud resource name."""
    if not name:
        return []
    if DYNAMIC_DATE_EXPR_RE.search(name):
        return [f"date-suffix-forbidden({kind}:dynamic-date)"]
    if VAR_INTERP_RE.fullmatch(name):  # a plain reference such as $PROJECT_ID
        return []
    if any(ch in name for ch in "$`{}<>"):
        return _template_violations(name, kind)

    is_project = kind == "gcp-project"
    violations = []
    if not (VALID_GCP_PROJECT_RE if is_project else VALID_SLUG_RE).match(name) or "--" in name:
        violations.append(f"invalid-gcp-project-id({name})" if is_project else f"invalid-cloud-slug({kind}:{name})")
    if DATE_SUFFIX_RE.search(name):
        violations.append(f"date-suffix-forbidden({kind}:{name})")
    if THROWAWAY_TOKEN_RE.search(name):
        violations.append(f"throwaway-name-forbidden({kind}:{name})")
    return violations


def validate_secret_name(raw_name: str) -> list[str]:
    name = raw_name.strip().upper()
    if name in FORBIDDEN_GH_SECRET_ALIASES:
        return [f"forbidden-secret-alias({name})"]
    for pattern, advice in GH_SECRET_NAMING_RULES:
        if pattern.search(name):
            return [f"non-canonical-secret-name({name}:{advice})"]
    return []
