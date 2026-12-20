"""Path, workflow, and diff pattern rules for the tier classifier."""
from __future__ import annotations

import re

DEFAULT_TRUSTED_ACTIONS = (
    "CodeGovernanceLab/*",
    "CodeGovernanceLab/PrGovernance",
    "actions/*",
    "github/*",
)

GOVERNANCE_PATHS = (
    ".github/governance",
    "governance/policy.json",
    "governance/autoland.json",
    "governance/merge_gate.py",
    "CODEOWNERS",
    ".github/CODEOWNERS",
)

WORKFLOW_PATH_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
USES_SHA_LINE_RE = re.compile(
    r"^(\s*(?:-\s*)?uses:\s*)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)((?:/[^\s@#]+)?)@([0-9a-f]{40})(\s*(?:#.*)?)$"
)
VERSION_COMMENT_RE = re.compile(r"^#(?:\s+v?[A-Za-z0-9._-]+)?$")

_PRIVILEGED_WORKFLOW_RES = (
    # Any mention of the secrets context except `secrets.GITHUB_TOKEN`: index, whole-context and inherit forms too.
    (re.compile(r"\bsecrets\b(?!\.GITHUB_TOKEN\b)"), "uses secrets"),
    (re.compile(r"(?:^|[\s{,])['\"]?environment['\"]?\s*:", re.M), "uses an environment"),
    (re.compile(r"\bself-hosted\b"), "runs on a self-hosted runner"),
    (re.compile(r"\bid-token\b"), "requests an OIDC token"),
    (re.compile(r"\b(pull_request_target|workflow_run)\b"), "privileged trigger"),
    # Any `write` scope, block or flow style, quoted keys too (`permissions: {"contents": write}`).
    (re.compile(r"\bwrite-all\b|[\s{,]['\"]?[a-z-]+['\"]?\s*:\s*['\"]?write\b"), "write permissions"),
)
_USES_RE = re.compile(r"(?:^|[\s{,])['\"]?uses['\"]?\s*:\s*['\"]?([^'\"\s#,}]+)", re.M)

SAFE_BINARY_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".pdf",
)
DOC_EXT_RE = re.compile(r"\.(?:md|markdown|txt|rst)$", re.I)
TEST_PATH_RE = re.compile(r"(?:^|/)(?:tests?|__tests__|spec)(?:/|$)|(?:\.|_)(?:test|spec)\.[^/]+$", re.I)

APPROVAL_PATH_RE = re.compile(
    r"(?:^|[/_.-])(?:approvals?|signoffs?|owner[_-]?approval|pilot[_-]?live|live[_-]?approval|"
    r"trading[_-]?approval|policy[_-]?overrides|v2[_-]?policy|envelope)(?:[/_.-]|$)|"
    r"(?:^|/)fuse[_-]?control/goldens(?:/|$)",
    re.I,
)
# Funds-path deny-list from AgentOps docs/ai-maintenance.md (PR #101).
# Applied ONLY to unattended agents (builder-autofix, QuantAIService ai-fix);
# Coordinator-supervised business PRs touching normal IB/QPK funds-path code
# stay GREEN unless they touch frozen items, live switches, limits, approval
# files, risk tier, deploys, secrets/IAM, or loosen governance rules.
UNATTENDED_FUNDS_DENY_RES = (
    # IB: application/ (pilot, pre-submit guard, execution, rebalance), entrypoints/, main.py, order/settlement routes
    re.compile(r"(?:^|/)src/interactive_brokers_platform/application(?:/|$)", re.I),
    re.compile(r"(?:^|/)entrypoints(?:/|$)", re.I),
    re.compile(r"(?:^|/)main\.py$", re.I),
    # QPK: common/ (execution state, pilot reservations, cap port), risk/, ibkr/
    re.compile(r"(?:^|/)src/quant_platform_kit/common(?:/|$)", re.I),
    re.compile(r"(?:^|/)(?:src/quant_platform_kit/)?(?:risk|ibkr)(?:/|$)", re.I),
    # QRS: runtime control, halt, account facts receivers
    re.compile(
        r"(?:^|[/_.-])(?:runtime[_-]?control|halt|account[_-]?facts|fuse[_-]?control|"
        r"quant[_-]?runtime[_-]?settings)(?:[/_.-]|$)",
        re.I,
    ),
)
FUNDS_PATH_RE = re.compile(
    r"(?:^|[/_.-])(?:trad(?:e|es|ing)|orders?|trade[_-]?execut\w*|order[_-]?execut\w*|"
    r"execution[_-]?(?:engine|guard|router|client|report|broker|mode|state)|brokers?|"
    r"ibkr|schwab|longbridge|longport|alpaca|binance|coinbase|pre[_-]?submit|"
    r"pilot[_-]?(?:reservation|guard|risk|broker)|cap[_-]?port|"
    r"funds?|money|cash|wallets?|payments?|billing|payouts?|transfers?|"
    r"withdraw(?:al)?s?|deposits?|ledgers?|accounting|settlements?|rebalanc(?:e|ing)|"
    r"sizing|positions?|portfolio|allocations?|kill[_-]?switch|live[_-]?switch|halt|"
    r"risk[_-]?(?:tier|limit|engine|guard|budget|cap)|strateg(?:y|ies)|margin|leverage|"
    r"treasury|escrow)(?:[/_.-]|$)",
    re.I,
)
MONEY_TRADING_DIFF_RE = re.compile(
    r"\b(?:live[_-]?trading|enable[_-]?live|pilot[_-]?live|live[_-]?mode|live[_-]?switch|"
    r"trading[_-]?enabled|allow[_-]?live|kill[_-]?switch|circuit[_-]?breaker|no[_-]?new[_-]?risk|"
    r"max[_-]?loss|daily[_-]?loss[_-]?limit|max[_-]?drawdown|position[_-]?limit|notional[_-]?limit|"
    r"capital[_-]?limit|max[_-]?order[_-]?(?:notional|size|qty|value)|max[_-]?position|"
    r"buying[_-]?power[_-]?limit|exposure[_-]?limit|leverage[_-]?limit|risk[_-]?limit|"
    r"risk[_-]?budget|stop[_-]?loss[_-]?limit|spending[_-]?limit|max[_-]?notional|max[_-]?exposure|"
    r"risk[_-]?tier|approval[_-]?status|owner[_-]?signoff|approved[_-]?by[_-]?owner)\b",
    re.I,
)

DEPLOY_WORKFLOW_PATH_RE = re.compile(
    r"^\.github/workflows/[^/]*(?:deploy|release|publish|rollback|prod(?:uction)?)[^/]*\.ya?ml$",
    re.I,
)
DEPLOY_PATH_RE = re.compile(
    r"(?:^|/)(?:deploy(?:ment)?s?|releases?|rollback|infra(?:structure)?|terraform|k8s|"
    r"kubernetes|helm|pulumi|ansible|cloudrun|cloudflare)(?:/|$)|"
    r"(?:^|/)(?:wrangler\.(?:toml|jsonc?)|vercel\.json|firebase\.json|fly\.toml|netlify\.toml|"
    r"Procfile|cloudbuild\.ya?ml|Dockerfile(?:\.[^/]+)?|docker-compose[^/]*|compose\.ya?ml)$|"
    r"\.(?:tf|tfvars|hcl)$",
    re.I,
)
DEPLOY_WORKFLOW_CONTENT_RE = re.compile(
    r"(?:^|[\s{,])['\"]?environment['\"]?\s*:\s*['\"]?[^'\"\n]*(?:prod|deploy|release|live|router-production)|"
    r"\b(?:wrangler\s+deploy|firebase\s+deploy|vercel\s+(?:deploy|--prod)|gcloud\s+run\s+deploy|"
    r"kubectl\s+apply|helm\s+(?:upgrade|install)|terraform\s+apply|flyctl\s+deploy|"
    r"aws\s+deploy|az\s+deployment)\b",
    re.I | re.M,
)

SECRETS_IAM_PATH_RE = re.compile(
    r"(?:^|[/_.-])(?:secrets?|iam|rbac|auth(?:entication|orization)?|oauth|credentials?|"
    r"kms|wif|service[_-]?accounts?|permissions?|vault|acl|trust[_-]?policy|"
    r"security[_-]?rules?|tokens?|signing|certs?)(?:[/_.-]|$)|"
    r"(?:^|/)\.env(?:[._-](?!(?:example|sample|template)$).*)?$|"
    r"\.(?:pem|key|p12|pfx|jks|keystore)$",
    re.I,
)
SECRETS_IAM_DIFF_RE = re.compile(
    r"\bsecrets\b(?!\.GITHUB_TOKEN\b)|"
    r"\bid-token\s*:\s*['\"]?write\b|"
    r"iam\.gserviceaccount\.com|workloadIdentityPools|\baws_iam_\w+|\bgoogle_project_iam\w*|"
    r"\bazurerm_role_assignment\b|\"Effect\"\s*:\s*\"Allow\"",
    re.I,
)

TEST_SKIP_RE = re.compile(
    r"\b(?:unittest\.skip(?:If|Unless)?|pytest\.mark\.(?:skip|skipif|xfail)|"
    r"(?:test|it|describe)\.skip|skipTest\s*\(|t\.Skip\w*\s*\()|@Ignore\b"
)
SAFETY_BYPASS_RE = re.compile(
    r"gitleaks:allow|pragma:\s*allowlist\s*secret|#\s*nosec\b|--no-verify\b|"
    r"\bcontinue-on-error\s*:\s*true\b|\ballow_failure\s*:\s*true\b",
    re.I,
)

GOVERNANCE_DOC_PATH_RE = re.compile(
    r"^(?:\.github/governance/|governance/|pr-governance/).*\.(?:md|markdown|txt|rst)$|"
    r"^(?:AGENTS|CLAUDE|GEMINI|SECURITY|CONTRIBUTING)\.md$",
    re.I,
)
GOVERNANCE_POLICY_JSON_RE = re.compile(
    r"^(?:\.github/governance|governance)/(?:policy|autoland)\.json$"
)
CODEOWNERS_PATH_RE = re.compile(r"^(?:\.github/)?CODEOWNERS$")
SECURITY_CONFIG_PATH_RE = re.compile(r"^(?:\.gitleaks\.toml|\.pre-commit-config\.yaml)$")
GOVERNANCE_CODE_PATH_RE = re.compile(
    r"^(?:\.github/governance/|governance/|pr-governance/|gates/)"
)
GATE_SYNC_TEST_PATH_RE = re.compile(r"^governance/tests/test_merge_gate(?:_[A-Za-z0-9_]+)?\.py$")
GOVERNANCE_DOC_LOOSEN_REMOVED_RE = re.compile(
    r"\b(?:never|must\s+not|must|required|forbidden|prohibit(?:ed)?|block(?:ing|s)?|"
    r"owner-approved|fail[- ]closed)\b|禁止|严禁|必须|不得|一律",
    re.I,
)
GOVERNANCE_DOC_LOOSEN_ADDED_RE = re.compile(
    r"\b(?:skip\s+(?:review|check|gate|approval)|bypass\s+(?:gate|check|review|approval)|"
    r"waive\s+(?:owner|review|approval)|disable\s+(?:gate|check|review|scan))\b|"
    r"跳过(?:审查|检查|门禁|审批)|绕过(?:门禁|检查|审批)|免除审批",
    re.I,
)

WORKFLOW_VERSION_KEY_RE = re.compile(
    r"^(\s*(?:-\s*)?(?:[A-Za-z0-9_-]*version|[A-Z0-9_]+_VERSION)\s*:\s*['\"]?)"
    r"(v?\d+(?:\.\d+){0,3}(?:-[A-Za-z0-9.]+)?)"
    r"(['\"]?\s*(?:#.*)?)$",
    re.I,
)
INLINE_PINNED_VERSION_RE = re.compile(
    r"([A-Za-z0-9_./-]+(?:@|==))(\d+(?:\.\d+){1,3}(?:-[A-Za-z0-9.]+)?)"
)
WORKFLOW_FORBIDDEN_VERSION_LINE_RE = re.compile(
    r"^\s*(?:-\s*)?(?:permissions|secrets|environment|on|if|runs-on|uses)\s*:|"
    r"\bsecrets\b(?!\.GITHUB_TOKEN\b)|\bid-token\b|\bwrite-all\b|\bself-hosted\b|"
    r"\b(?:pull_request_target|workflow_run)\b",
    re.I,
)

DOC_ONLY_EXCLUDED_RE = re.compile(
    r"(?:^|/)(?:AGENTS|CLAUDE|GEMINI)\.md$|^\.github/|^governance/|^pr-governance/|"
    r"(?:^|/)policy[^/]*\.json$|(?:^|/)CODEOWNERS$",
    re.I,
)


def matches_unattended_funds_deny_list(path: str, extra_rules: list[str] | tuple[str, ...] = ()) -> bool:
    """True when `path` hits the funds-path deny-list from AgentOps docs/ai-maintenance.md (PR #101)."""
    clean = str(path or "").strip()
    if not clean:
        return False
    if any(_matches_rule(clean, rule) for rule in (extra_rules or ())):
        return True
    norm = _norm_path(clean)
    if any(rx.search(clean) or rx.search(norm) for rx in UNATTENDED_FUNDS_DENY_RES):
        return True
    return bool(FUNDS_PATH_RE.search(norm))


def _norm_path(path: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", path or "").lower()


def _matches_rule(path: str, rule: str) -> bool:
    clean = str(rule or "").strip()
    if not clean:
        return False
    return path == clean or path.startswith(clean.rstrip("/") + "/")


def privileged_workflow_reason(text: str) -> str:
    """Why a workflow file is privileged (needs the owner to change), or '' when it is not."""
    for rx, why in _PRIVILEGED_WORKFLOW_RES:
        if rx.search(text):
            return why
    if not re.search(r"^permissions\s*:", text, re.M):
        return "no top-level permissions (default token scope)"
    for ref in _USES_RE.findall(text):
        if ref.startswith("./"):
            continue
        if ref.startswith("docker://"):
            if not re.search(r"@sha256:[0-9a-f]{64}\Z", ref):
                return f"unpinned uses: {ref}"
            continue
        if not re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref):
            return f"unpinned uses: {ref}"
    return ""


def is_trusted_action(action_repo: str, trusted_actions=DEFAULT_TRUSTED_ACTIONS) -> bool:
    """True when `owner/repo` matches a trusted action entry (`owner/repo` or `owner/*`)."""
    repo = str(action_repo or "").strip().lower()
    if not repo or "/" not in repo:
        return False
    owner = repo.split("/", 1)[0]
    for raw in trusted_actions or ():
        rule = str(raw or "").strip().lower().rstrip("/")
        if not rule:
            continue
        if rule.endswith("/*"):
            if owner == rule[:-2]:
                return True
        elif repo == rule:
            return True
    return False


def is_deploy_workflow_path(path: str) -> bool:
    return bool(DEPLOY_WORKFLOW_PATH_RE.match(path or ""))


def is_deploy_workflow_content(text: str | None) -> bool:
    return bool(text and DEPLOY_WORKFLOW_CONTENT_RE.search(text))


def _is_governance_path(path: str) -> bool:
    return any(_matches_rule(path, p) for p in GOVERNANCE_PATHS) or bool(
        GOVERNANCE_DOC_PATH_RE.match(path)
        or GOVERNANCE_POLICY_JSON_RE.match(path)
        or CODEOWNERS_PATH_RE.match(path)
        or SECURITY_CONFIG_PATH_RE.match(path)
        or GOVERNANCE_CODE_PATH_RE.match(path)
    )


def is_protected_path(path: str, extra_red_paths: list[str] | tuple[str, ...] = ()) -> bool:
    """Agent/governance instruction files, approval paths and red lists: never downgraded."""
    clean = str(path or "").strip()
    if not clean:
        return True
    return bool(
        DOC_ONLY_EXCLUDED_RE.search(clean)
        or _is_governance_path(clean)
        or APPROVAL_PATH_RE.search(_norm_path(clean))
        or APPROVAL_PATH_RE.search(clean)
        or any(_matches_rule(clean, r) for r in extra_red_paths)
    )


def _is_md_or_docs(path: str) -> bool:
    low = str(path or "").strip().lower()
    return ".." not in low.split("/") and (low.endswith(".md") or low.startswith("docs/"))


def is_test_related_path(path: str) -> bool:
    return bool(TEST_PATH_RE.search(str(path or "")))


def is_docs_only_path(path: str) -> bool:
    """Documentation (`*.md`, `docs/**`) that is not protected and not a (non-markdown) test file."""
    if not _is_md_or_docs(path) or is_protected_path(path):
        return False
    return str(path).lower().endswith(".md") or not is_test_related_path(path)


def is_funds_path_repo(repo: str, pol: dict | None) -> bool:
    """Fail-closed: a repo is funds-path when its policy says so, declares funds paths, or its name looks like one."""
    pol = pol or {}
    if pol.get("funds_path_repo"):
        return True
    if any(str(x).strip() for x in (list(pol.get("funds_paths") or []) + list(pol.get("unattended_funds_deny_paths") or []))):
        return True
    name = str(repo or "").split("/")[-1]
    norm = _norm_path(name)
    return bool(
        FUNDS_PATH_RE.search(norm)
        or any(rx.search(name) or rx.search(norm) for rx in UNATTENDED_FUNDS_DENY_RES)
    )
