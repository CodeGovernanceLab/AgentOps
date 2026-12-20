"""Three-tier Owner notification classifier using governance-native signals only.

Tiers (highest wins across all changed files; defaults to RED when uncertain):
  - RED: money/trading (live switches, limits, approval files, risk tier,
    unattended AI changes to funds-path code), production deploys, secrets/IAM,
    any change that loosens a safety or governance rule, changes to the
    coordinator repository itself, or any uncertain classification.
  - YELLOW: governance changes that only tighten rules or only touch docs,
    SHA-only pin bumps of trusted actions, workflow version bumps, or
    strictly additive unprivileged read-only CI workflows.
  - GREEN: ordinary code, ordinary docs, and patch/minor dependency updates.

Local coordinator reviews or prose claims in PR bodies/comments are NEVER used
as signals.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.parse
from typing import Any

TIER_GREEN = "GREEN"
TIER_YELLOW = "YELLOW"
TIER_RED = "RED"
TIER_ORDER = {TIER_GREEN: 0, TIER_YELLOW: 1, TIER_RED: 2}

URGENCY_IMMEDIATE = "immediate"
URGENCY_DAILY_DIGEST = "daily_digest"
URGENCY_NONE = "none"

URGENT_RED_CATEGORIES = frozenset({
    "money_trading",
    "secrets_iam",
    "production_deploy",
    "rule_loosening",
    "coordinator_self",
    "uncertain",
    "incident",
    "should_be_red",
    "workflow_untrusted_pin",
    "workflow_unverified_pin",
    "workflow_mixed",
})
_URGENT_REASON_RE = re.compile(
    r"\b(?:no progress|waiting too long|refused the merge|behind base|incident|failed|"
    r"deploy|secret|iam|oidc|money|trading|live switch|funds-path|unattended|loosen|bypass|"
    r"should[_-]?be[_-]?red)\b",
    re.I,
)


def classify_red_urgency(
    tier: str,
    categories: list[str] | set[str] | tuple[str, ...] = (),
    *,
    reason: str = "",
    uncertain: bool = False,
) -> str:
    """Split RED cards into immediate alerts vs daily-digest batches (fail closed to immediate).

    Immediate only for: money/trading, secrets/IAM, production deploys, rule loosening,
    incidents/failures, coordinator self-changes, and any uncertain classification.
    Other RED items (e.g. non-loosening governance config, non-deploy workflow edits)
    batch into the daily digest card.
    """
    t = str(tier or TIER_RED).strip().upper()
    if t == TIER_GREEN:
        return URGENCY_NONE
    if t != TIER_RED:
        return URGENCY_IMMEDIATE
    cats = {str(c).strip().lower() for c in (categories or ()) if str(c).strip()}
    if uncertain or not cats:
        return URGENCY_IMMEDIATE
    if cats & URGENT_RED_CATEGORIES:
        return URGENCY_IMMEDIATE
    if reason and _URGENT_REASON_RE.search(reason):
        return URGENCY_IMMEDIATE
    return URGENCY_DAILY_DIGEST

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

# Governance-native signals identifying unattended agents (builder-autofix, QuantAIService ai-fix).
DEFAULT_UNATTENDED_AUTHORS = ("qsl-ai-fixer", "agentops-autofix")
DEFAULT_UNATTENDED_BRANCH_PREFIXES = (
    "ai-fix/",
    "autofix/",
    "builder-autofix/",
    "chore/weekly-cleanup-",
)
DEFAULT_UNATTENDED_LABELS = (
    "ai-fix",
    "builder-autofix",
    "unattended-ai",
    "batch-hygiene",
)
DEFAULT_UNATTENDED_CLAIM_PREFIXES = (
    "actions-autofix@",
    "builder-autofix@",
    "ai-fix@",
)
_CLAIM_MARK = "<!-- agentops-claim "
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_PUSH_ACTIVITY_TYPES = frozenset({"push", "branch_creation", "force_push"})
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def _extract_after_cursor(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    vals = urllib.parse.parse_qs(parsed.query).get("after") or []
    return str(vals[0]).strip() if vals else ""


def collect_cursor_pages(fetch_page_fn, first_url: str, *, max_pages: int = 10) -> list | None:
    """Follow Link rel="next" cursor pagination and fail closed (None) unless completeness is confirmed.

    Returns None on HTTP errors, non-list responses, repeated URLs/cursors, or
    when a rel="next" link still remains after reaching ``max_pages``.
    """
    out: list = []
    seen_urls: set[str] = set()
    seen_cursors: set[str] = set()
    next_url: str | None = first_url
    pages = 0
    while next_url:
        if pages >= max_pages:
            return None
        if next_url in seen_urls:
            return None
        cursor = _extract_after_cursor(next_url)
        if cursor and cursor in seen_cursors:
            return None
        seen_urls.add(next_url)
        if cursor:
            seen_cursors.add(cursor)
        try:
            status, data, link_header = fetch_page_fn(next_url)
        except Exception:
            return None
        if status != 200 or not isinstance(data, list):
            return None
        out.extend(data)
        pages += 1
        m = _NEXT_LINK_RE.search(link_header or "")
        next_url = m.group(1).strip() if m else None
    return out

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


def _norm_login_key(login: str) -> str:
    s = str(login or "").strip().lower()
    if s.startswith("app/"):
        s = s[4:]
    return s[:-5] if s.endswith("[bot]") else s


def _unattended_author_keys(pol: dict | None = None, autofix_login: str = "agentops-autofix") -> set[str]:
    pol = pol if isinstance(pol, dict) else {}
    keys = {
        _norm_login_key(a)
        for a in (pol.get("unattended_authors") or DEFAULT_UNATTENDED_AUTHORS)
        if str(a).strip()
    }
    for extra in (autofix_login, "qsl-ai-fixer"):
        k = _norm_login_key(extra)
        if k:
            keys.add(k)
    return keys


def _parse_activity_ts(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _is_supervised_push_actor(
    actor_login: str,
    actor_type: str,
    *,
    builder_key: str,
    owner_key: str,
    unattended_keys: set[str],
) -> bool:
    key = _norm_login_key(actor_login)
    if not key or key in unattended_keys:
        return False
    if actor_type == "Bot":
        return bool(builder_key) and key == builder_key
    if actor_type == "User" and owner_key:
        return actor_login.strip().lower() == owner_key
    return False


def _strict_int_id(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _valid_push_actor(entry: dict) -> tuple[str | None, str]:
    actor = entry.get("actor")
    if not isinstance(actor, dict):
        return None, ""
    login = str(actor.get("login") or "").strip()
    atype = str(actor.get("type") or "").strip()
    if not login or atype not in ("Bot", "User"):
        return None, ""
    return login, atype


def _collect_head_push_entries(
    push_activity: list[dict], expected_ref: str, head_sha: str
) -> tuple[list[dict] | None, str]:
    matches: list[dict] = []
    for item in push_activity:
        if not isinstance(item, dict):
            return None, "ambiguous GitHub push activity entry"
        if str(item.get("activity_type") or "").strip().lower() not in _PUSH_ACTIVITY_TYPES:
            continue
        ref = str(item.get("ref") or "").strip()
        after = str(item.get("after") or "").strip().lower()
        if ref == expected_ref and after == head_sha:
            matches.append(item)
        elif not ref and after == head_sha:
            return None, f"ambiguous push activity ref for head {head_sha[:7]}"
    if not matches:
        return None, f"no GitHub push activity found for head {head_sha[:7]} on {expected_ref}"
    return matches, ""


def _select_latest_head_push(
    head_matches: list[dict], head_sha: str
) -> tuple[dict | None, dt.datetime | None, int | None, str, str, str]:
    """Select the latest confirmable push record for ``head_sha`` or fail closed."""
    parsed_rows: list[tuple[dict, dt.datetime, int | None, str, str]] = []
    for item in head_matches:
        ts = _parse_activity_ts(item.get("timestamp"))
        if ts is None:
            return None, None, None, "", "", f"ambiguous push timestamp for head {head_sha[:7]}"
        login, atype = _valid_push_actor(item)
        if login is None:
            return None, None, None, "", "", f"ambiguous push actor identity for head {head_sha[:7]}"
        parsed_rows.append((item, ts, _strict_int_id(item.get("id")), login, atype))

    max_ts = max(row[1] for row in parsed_rows)
    top = [row for row in parsed_rows if row[1] == max_ts]
    if len(top) == 1:
        item, ts, eid, login, atype = top[0]
        return item, ts, eid, login, atype, ""

    # Same-second repeated pushes of the same SHA require distinct integer IDs to confirm latest order.
    ids = [row[2] for row in top]
    if any(eid is None for eid in ids) or len(set(ids)) != len(ids):
        return None, None, None, "", "", f"ambiguous same-second push ordering for head {head_sha[:7]}"
    item, ts, eid, login, atype = max(top, key=lambda row: row[2])
    return item, ts, eid, login, atype, ""


def _classify_later_push_risk(
    push_activity: list[dict],
    latest_head: dict,
    head_ts: dt.datetime,
    head_id: int | None,
    *,
    expected_ref: str,
    commit_set: set[str],
    unattended_keys: set[str],
) -> tuple[str | None, str | None]:
    """Return (failure_reason, actor_login) if any later or unorderable push threatens supervision."""
    for item in push_activity:
        if item is latest_head:
            continue
        if not isinstance(item, dict):
            return "ambiguous GitHub push activity entry", None
        if str(item.get("activity_type") or "").strip().lower() not in _PUSH_ACTIVITY_TYPES:
            continue
        ref = str(item.get("ref") or "").strip()
        after = str(item.get("after") or "").strip().lower()
        if not ref and commit_set and after in commit_set:
            return f"ambiguous push activity ref for commit {after[:7]}", None
        if ref != expected_ref and not (commit_set and after in commit_set):
            continue
        item_ts = _parse_activity_ts(item.get("timestamp"))
        if item_ts is None:
            return "ambiguous push timestamp; cannot confirm push ordering", None
        if item_ts < head_ts:
            continue
        if item_ts == head_ts:
            item_id = _strict_int_id(item.get("id"))
            if item_id is None or head_id is None or item_id == head_id:
                return "ambiguous same-second push ordering on PR branch", None
            if item_id < head_id:
                continue
        # Strictly later push (item_ts > head_ts, or same-second with item_id > head_id).
        alogin, _ = _valid_push_actor(item)
        if alogin is None:
            return "ambiguous actor on later push to PR branch", None
        if _norm_login_key(alogin) in unattended_keys:
            return f"unattended push by `{alogin}` occurred after supervised push", alogin
    return None, None


def verify_supervised_push_proof(
    pr: dict | None,
    push_activity: list[dict] | None,
    *,
    builder_login: str = "cgl-agent-builder",
    owner_login: str = "",
    autofix_login: str = "agentops-autofix",
    pol: dict | None = None,
    pr_commit_shas: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str, str | None]:
    """Verify positive GitHub-native push-activity proof that head_sha came from a supervised session."""
    head = (pr if isinstance(pr, dict) else {}).get("head") or {}
    head_sha = str(head.get("sha") or "").strip().lower()
    head_ref = str(head.get("ref") or "").strip()
    if not _SHA40_RE.fullmatch(head_sha) or not head_ref:
        return False, "missing PR head_sha or head_ref for supervision proof", None
    if not isinstance(push_activity, list) or not push_activity:
        return False, "missing or unreadable GitHub push activity for head_sha", None

    expected_ref = f"refs/heads/{head_ref}"
    head_matches, err = _collect_head_push_entries(push_activity, expected_ref, head_sha)
    if head_matches is None:
        return False, err, None
    latest_head, head_ts, head_id, actor_login, actor_type, err = _select_latest_head_push(head_matches, head_sha)
    if latest_head is None or head_ts is None:
        return False, err, None

    unattended_keys = _unattended_author_keys(pol, autofix_login)
    if _norm_login_key(actor_login) in unattended_keys:
        return False, f"head {head_sha[:7]} was pushed by unattended agent `{actor_login}`", actor_login
    if not _is_supervised_push_actor(
        actor_login, actor_type,
        builder_key=_norm_login_key(builder_login),
        owner_key=str(owner_login or "").strip().lower(),
        unattended_keys=unattended_keys,
    ):
        return False, f"head {head_sha[:7]} push actor `{actor_login}` is not Builder App or Owner", actor_login

    commit_set = {s for raw in (pr_commit_shas or ()) if _SHA40_RE.fullmatch(s := str(raw).strip().lower())}
    later_err, later_actor = _classify_later_push_risk(
        push_activity, latest_head, head_ts, head_id,
        expected_ref=expected_ref, commit_set=commit_set, unattended_keys=unattended_keys,
    )
    if later_err:
        return False, later_err, later_actor
    return True, f"verified supervised push by `{actor_login}` for `{head_sha[:7]}`", actor_login


def _evaluate_funds_path_guard(
    fname: str,
    *,
    is_unattended: bool,
    unattended_signals: list[str],
    supervision_proof: dict,
) -> tuple[str | None, bool]:
    if is_unattended:
        return f"unattended AI ({', '.join(unattended_signals[:3])}) touches funds-path deny-list `{fname}`", False
    if not supervision_proof["verified"]:
        why = supervision_proof["reason"]
        ambig = any(tok in why for tok in ("missing", "ambiguous", "conflicting", "no GitHub push"))
        return f"funds-path deny-list `{fname}` lacks supervision proof ({why})", ambig
    return None, False


def _autofix_bot_pushed_branch(
    pr: dict | None,
    push_activity: list[dict] | None,
    *,
    autofix_login: str,
    pol: dict | None = None,
    pr_commit_shas: set[str] | list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True (fail-closed) unless push_activity proves head_sha was pushed and no unattended actor pushed to the PR branch."""
    if not isinstance(push_activity, list) or not push_activity:
        return True
    head = (pr if isinstance(pr, dict) else {}).get("head") or {}
    head_ref = str(head.get("ref") or "").strip()
    head_sha = str(head.get("sha") or "").strip().lower()
    if not head_ref or not _SHA40_RE.fullmatch(head_sha):
        return True
    expected_ref = f"refs/heads/{head_ref}"
    commit_set = {s for raw in (pr_commit_shas or ()) if _SHA40_RE.fullmatch(s := str(raw).strip().lower())}
    unattended_keys = _unattended_author_keys(pol, autofix_login)
    matched_head = False
    for item in push_activity:
        if not isinstance(item, dict) or item.get("activity_type") not in _PUSH_ACTIVITY_TYPES:
            continue
        ref = str(item.get("ref") or "").strip()
        after = str(item.get("after") or "").strip().lower()
        if not ref and commit_set and after in commit_set:
            return True
        if ref != expected_ref and not (commit_set and after in commit_set):
            continue
        alogin, _ = _valid_push_actor(item)
        if alogin is None or _norm_login_key(alogin) in unattended_keys:
            return True
        if ref == expected_ref and after == head_sha:
            matched_head = True
    return not matched_head


def detect_unattended_agent(
    pr: dict | None,
    comments: list[dict] | None = None,
    *,
    builder_login: str = "cgl-agent-builder",
    autofix_login: str = "agentops-autofix",
    pol: dict | None = None,
    push_activity: list[dict] | None = None,
    pr_commit_shas: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, list[str]]:
    """Detect unattended AI PRs/edits using governance-native GitHub signals only.

    Separates unattended agents (`builder-autofix`, QuantAIService `ai-fix`) from
    Coordinator-supervised business PRs using:
      1. Author identity: GitHub App bot login (e.g. `agentops-autofix[bot]`, `qsl-ai-fixer[bot]`).
      2. Head branch prefix: `ai-fix/`, `autofix/`, `builder-autofix/`, `chore/weekly-cleanup-`.
      3. PR labels: `ai-fix`, `builder-autofix`, `unattended-ai`, `batch-hygiene`.
      4. Builder/Autofix-bot-authored `<!-- agentops-claim {"agent": "actions-autofix@github", ...} -->`
         comment showing `builder-autofix` claimed and edited the PR unattended.
    """
    pr = pr if isinstance(pr, dict) else {}
    pol = pol if isinstance(pol, dict) else {}
    signals: list[str] = []

    authors = _unattended_author_keys(pol, autofix_login)
    branch_prefixes = tuple(
        str(p).strip().lower()
        for p in (pol.get("unattended_branch_prefixes") or DEFAULT_UNATTENDED_BRANCH_PREFIXES)
        if str(p).strip()
    )
    unattended_labels = {
        str(lb).strip().lower()
        for lb in (pol.get("unattended_labels") or DEFAULT_UNATTENDED_LABELS)
        if str(lb).strip()
    }
    claim_prefixes = tuple(
        str(p).strip().lower()
        for p in (pol.get("unattended_claim_prefixes") or DEFAULT_UNATTENDED_CLAIM_PREFIXES)
        if str(p).strip()
    )

    user = pr.get("user") or {}
    login = str(user.get("login") or "").strip()
    if user.get("type") == "Bot" and _norm_login_key(login) in authors:
        signals.append(f"author:{login}")

    head_ref = str((pr.get("head") or {}).get("ref") or "").strip()
    low_ref = head_ref.lower()
    for prefix in branch_prefixes:
        if low_ref.startswith(prefix):
            signals.append(f"branch:{head_ref}")
            break

    for lb in pr.get("labels") or []:
        name = str(lb.get("name") if isinstance(lb, dict) else lb).strip()
        if name and name.lower() in unattended_labels:
            sig = f"label:{name}"
            if sig not in signals:
                signals.append(sig)

    builder_key = _norm_login_key(builder_login)
    autofix_key = _norm_login_key(autofix_login)
    claim_bot_keys = {k for k in (builder_key, autofix_key) if k}
    distinct_autofix_never_pushed = (
        bool(autofix_key)
        and autofix_key != builder_key
        and not _autofix_bot_pushed_branch(
            pr, push_activity, autofix_login=autofix_login, pol=pol, pr_commit_shas=pr_commit_shas,
        )
    )
    for c in comments or []:
        if not isinstance(c, dict):
            continue
        cuser = c.get("user") or {}
        c_key = _norm_login_key(cuser.get("login") or "")
        if cuser.get("type") != "Bot" or c_key not in claim_bot_keys:
            continue
        body = str(c.get("body") or "")
        if not body.startswith(_CLAIM_MARK) or " -->" not in body:
            continue
        try:
            payload = json.loads(body[len(_CLAIM_MARK):body.index(" -->")])
        except ValueError:
            continue
        agent = str((payload or {}).get("agent") or "").strip()
        if agent and any(agent.lower().startswith(p) for p in claim_prefixes):
            # A no-op claim posted by the dedicated autofix App does not mean
            # autofix edited code when GitHub push activity proves zero pushes
            # by any unattended actor on the PR branch.
            if c_key == autofix_key and distinct_autofix_never_pushed:
                continue
            sig = f"claim:{agent}"
            if sig not in signals:
                signals.append(sig)

    return bool(signals), signals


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


def is_real_workflow_uses_line(full_lines: list[str], line_idx: int) -> tuple[bool, str]:
    """Verify using the full YAML file that line_idx is a real GitHub Actions step/job `uses:` entry."""
    if line_idx < 0 or line_idx >= len(full_lines):
        return False, "changed line out of file bounds"
    line = full_lines[line_idx]
    cur_indent = len(line) - len(line.lstrip(" \t"))
    is_list_uses = bool(re.match(r"^\s*-\s+uses\s*:", line))
    ancestors: list[tuple[bool, str]] = []
    key_re = re.compile(r"^\s*(-\s+)?([A-Za-z0-9_.-]+)\s*:")
    for prev in reversed(full_lines[:line_idx]):
        stripped = prev.strip()
        if not stripped or stripped.startswith("#"):
            continue
        prev_indent = len(prev) - len(prev.lstrip(" \t"))
        if prev_indent < cur_indent:
            m = key_re.match(prev)
            if not m:
                return False, "unrecognized YAML parent above uses line"
            is_dash = bool(m.group(1))
            key = m.group(2)
            ancestors.append((is_dash, key))
            cur_indent = prev_indent
            if cur_indent == 0:
                break
    if is_list_uses:
        if (len(ancestors) == 3 and ancestors[0] == (False, "steps")
                and not ancestors[1][0] and ancestors[2] == (False, "jobs")):
            return True, ""
        return False, "step list uses line has invalid YAML ancestor chain"
    if (len(ancestors) == 4 and ancestors[0][0] and ancestors[0][1] not in ("run", "with", "env")
            and ancestors[1] == (False, "steps") and not ancestors[2][0] and ancestors[3] == (False, "jobs")):
        return True, ""
    if (len(ancestors) == 2 and not ancestors[0][0]
            and ancestors[0][1] not in ("run", "with", "env", "outputs", "defaults", "services", "strategy")
            and ancestors[1] == (False, "jobs")):
        return True, ""
    return False, "uses line nested under non-action YAML block"


def parse_pure_workflow_sha_patch(
    patch: str,
    full_lines: list[str],
) -> tuple[bool, list[tuple[str, str]], str]:
    """Accept only line-for-line `uses: owner/repo[/path]@<40-hex-sha>` replacements verified against full_lines."""
    if not isinstance(patch, str) or not patch.strip():
        return False, [], "missing patch"
    if not isinstance(full_lines, list) or not full_lines:
        return False, [], "missing full workflow file lines"
    replacements: list[tuple[str, str]] = []
    removed: list[str] = []
    added: list[tuple[str, int]] = []
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    new_line_no = 0

    def flush() -> tuple[bool, str]:
        if not removed and not added:
            return True, ""
        if len(removed) != len(added):
            return False, "asymmetric diff lines"
        for old_line, (new_line, line_no) in zip(removed, added):
            m_old = USES_SHA_LINE_RE.match(old_line)
            m_new = USES_SHA_LINE_RE.match(new_line)
            if not m_old or not m_new:
                return False, "non-uses line modified"
            if (m_old.group(1), m_old.group(2), m_old.group(3)) != (m_new.group(1), m_new.group(2), m_new.group(3)):
                return False, "action reference or indentation changed"
            if m_old.group(4) == m_new.group(4):
                return False, "SHA unchanged"
            for comment in (m_old.group(5).strip(), m_new.group(5).strip()):
                if comment and not VERSION_COMMENT_RE.match(comment):
                    return False, "non-version comment modified"
            ok_pos, pos_reason = is_real_workflow_uses_line(full_lines, line_no - 1)
            if not ok_pos:
                return False, pos_reason
            replacements.append((m_new.group(2), m_new.group(4)))
        removed.clear()
        added.clear()
        return True, ""

    for raw in patch.splitlines():
        if raw.startswith("@@"):
            ok, reason = flush()
            if not ok:
                return False, [], reason
            m_h = hunk_re.match(raw)
            if not m_h:
                return False, [], "malformed hunk header"
            new_line_no = int(m_h.group(1))
            continue
        if raw.startswith("\\"):
            if removed or added:
                return False, [], "newline marker inside change block"
            continue
        if raw.startswith("-"):
            if added:
                ok, reason = flush()
                if not ok:
                    return False, [], reason
            removed.append(raw[1:])
        elif raw.startswith("+"):
            added.append((raw[1:], new_line_no))
            new_line_no += 1
        else:
            ok, reason = flush()
            if not ok:
                return False, [], reason
            new_line_no += 1
    ok, reason = flush()
    if not ok:
        return False, [], reason
    if not replacements:
        return False, [], "no SHA replacements found"
    return True, replacements, "ok"


def _is_version_only_line_change(old_line: str, new_line: str) -> bool:
    if old_line == new_line:
        return False
    if WORKFLOW_FORBIDDEN_VERSION_LINE_RE.search(old_line) or WORKFLOW_FORBIDDEN_VERSION_LINE_RE.search(new_line):
        return False
    m_old = WORKFLOW_VERSION_KEY_RE.match(old_line)
    m_new = WORKFLOW_VERSION_KEY_RE.match(new_line)
    if m_old and m_new:
        old_suffix = m_old.group(3).split("#", 1)[0].strip()
        new_suffix = m_new.group(3).split("#", 1)[0].strip()
        return (
            m_old.group(1) == m_new.group(1)
            and old_suffix == new_suffix
            and m_old.group(2) != m_new.group(2)
        )
    old_pins = list(INLINE_PINNED_VERSION_RE.finditer(old_line))
    new_pins = list(INLINE_PINNED_VERSION_RE.finditer(new_line))
    if old_pins and len(old_pins) == len(new_pins):
        old_skeleton = INLINE_PINNED_VERSION_RE.sub(r"\1<VER>", old_line)
        new_skeleton = INLINE_PINNED_VERSION_RE.sub(r"\1<VER>", new_line)
        if old_skeleton == new_skeleton:
            changed_any = any(o.group(2) != n.group(2) for o, n in zip(old_pins, new_pins))
            same_names = all(o.group(1) == n.group(1) for o, n in zip(old_pins, new_pins))
            return changed_any and same_names
    return False


def is_workflow_version_bump_patch(
    patch: str,
    full_lines: list[str] | None = None,
    trusted_actions=DEFAULT_TRUSTED_ACTIONS,
) -> tuple[bool, list[tuple[str, str]], str]:
    """True when every diff line in a workflow only bumps version pins or trusted-action SHAs."""
    if not isinstance(patch, str) or not patch.strip():
        return False, [], "missing patch"
    removed: list[str] = []
    added: list[tuple[str, int]] = []
    sha_targets: list[tuple[str, str]] = []
    changes = 0
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    new_line_no = 0

    def flush() -> tuple[bool, str]:
        nonlocal changes
        if not removed and not added:
            return True, ""
        if len(removed) != len(added):
            return False, "asymmetric workflow diff"
        for old_line, (new_line, line_no) in zip(removed, added):
            m_old = USES_SHA_LINE_RE.match(old_line)
            m_new = USES_SHA_LINE_RE.match(new_line)
            if m_old and m_new:
                if (m_old.group(1), m_old.group(2), m_old.group(3)) != (m_new.group(1), m_new.group(2), m_new.group(3)):
                    return False, "action reference changed"
                if m_old.group(4) == m_new.group(4):
                    return False, "SHA unchanged"
                for comment in (m_old.group(5).strip(), m_new.group(5).strip()):
                    if comment and not VERSION_COMMENT_RE.match(comment):
                        return False, "non-version comment modified"
                if not full_lines:
                    return False, "missing full workflow file lines"
                ok_pos, pos_reason = is_real_workflow_uses_line(full_lines, line_no - 1)
                if not ok_pos:
                    return False, pos_reason
                if not is_trusted_action(m_new.group(2), trusted_actions):
                    return False, f"untrusted action: {m_new.group(2)}"
                sha_targets.append((m_new.group(2), m_new.group(4)))
                changes += 1
            elif _is_version_only_line_change(old_line, new_line):
                changes += 1
            else:
                return False, "non-version workflow line modified"
        removed.clear()
        added.clear()
        return True, ""

    for raw in patch.splitlines():
        if raw.startswith("@@"):
            ok, reason = flush()
            if not ok:
                return False, [], reason
            m_h = hunk_re.match(raw)
            if not m_h:
                return False, [], "malformed hunk header"
            new_line_no = int(m_h.group(1))
            continue
        if raw.startswith("\\"):
            if removed or added:
                return False, [], "newline marker inside change block"
            continue
        if raw.startswith("-"):
            if added:
                ok, reason = flush()
                if not ok:
                    return False, [], reason
            removed.append(raw[1:])
        elif raw.startswith("+"):
            added.append((raw[1:], new_line_no))
            new_line_no += 1
        else:
            ok, reason = flush()
            if not ok:
                return False, [], reason
            new_line_no += 1
    ok, reason = flush()
    if not ok:
        return False, [], reason
    if changes == 0:
        return False, [], "no version changes found"
    return True, sha_targets, "ok"


# ---- Policy JSON tightening vs loosening -----------------------------------

_MODE_RANK = {"local": 0, "report-only": 1, "enforce": 2}
_AI_REVIEW_RANK = {"advisory": 0, "required": 1}
_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}  # higher blocks more severities -> stricter
_DEP_MAJOR_RANK = {"review": 0, "owner": 1}
_DEPLOY_URGENCY_RANK = {"daily_digest": 0, "immediate": 1}

_STRICTER_WHEN_TRUE_DEFAULTS = {
    "require_owner_approval_on_r2": False,
    "require_owner_label_for_protected": False,
    "require_clearing_label_on_r2": True,
    "block_unresolved_threads": True,
    "merge_deploys": False,
    "funds_path_repo": False,
    "require_review": True,
    "enabled": True,
    "oscillation": True,
}
_STRICTER_WHEN_FALSE_DEFAULTS = {
    "dependabot_template_exemption": False,
}
_PROTECTED_LIST_KEYS = frozenset({
    "r2_paths", "owner_paths", "owner_approval_paths", "red_paths", "funds_paths",
})
_EXEMPTION_LIST_KEYS = frozenset({
    "r0_paths", "dependabot_auto", "agent_dispatch", "ops_dispatch",
    "ops_toggle", "flake_rerun_jobs", "trusted_actions",
})
_UPPER_BOUND_NUM_DEFAULTS = {
    "max_r1_diff_lines": 500,
    "max_evidence_age_hours": 168,
    "max_flake_reruns": 3,
    "lease_hours": 12,
    "same_fingerprint": 3,
    "max_hours": 72,
    "max_fix_rounds": 5,
}
_LOWER_BOUND_NUM_DEFAULTS = {
    "ai_review_wait_minutes": 30,
    "ai_review_followup_wait_minutes": 5,
}


def _compare_policy_dicts(base: dict, head: dict, prefix: str = "") -> tuple[bool, list[str], list[str]]:
    """Return (tightened_any, loosen_reasons, uncertain_reasons)."""
    tightened = False
    loosened: list[str] = []
    uncertain: list[str] = []
    for key in sorted(set(base.keys()) | set(head.keys())):
        full_key = f"{prefix}.{key}" if prefix else key
        in_base = key in base
        in_head = key in head
        bval = base.get(key)
        hval = head.get(key)
        if in_base and in_head and bval == hval:
            continue

        if key in ("autoland", "stuck"):
            if (in_base and not isinstance(bval, dict)) or (in_head and not isinstance(hval, dict)):
                uncertain.append(f"{full_key} type changed")
                continue
            t_sub, l_sub, u_sub = _compare_policy_dicts(bval or {}, hval or {}, full_key)
            tightened = tightened or t_sub
            loosened.extend(l_sub)
            uncertain.extend(u_sub)
            continue

        if key == "mode":
            br = _MODE_RANK.get(str(bval) if in_base else "")
            hr = _MODE_RANK.get(str(hval) if in_head else "")
            if br is None or hr is None:
                uncertain.append(f"{full_key} unknown mode transition")
            elif hr < br:
                loosened.append(f"{full_key} loosened ({bval} -> {hval})")
            elif hr > br:
                tightened = True
            continue

        if key == "ai_review":
            br = _AI_REVIEW_RANK.get(str(bval) if in_base else "advisory")
            hr = _AI_REVIEW_RANK.get(str(hval) if in_head else "advisory")
            if br is None or hr is None:
                uncertain.append(f"{full_key} unknown ai_review transition")
            elif hr < br:
                loosened.append(f"{full_key} loosened ({bval or 'advisory'} -> {hval or 'advisory'})")
            elif hr > br:
                tightened = True
            continue

        if key == "dependabot_major":
            br = _DEP_MAJOR_RANK.get(str(bval) if in_base else "review")
            hr = _DEP_MAJOR_RANK.get(str(hval) if in_head else "review")
            if br is None or hr is None:
                uncertain.append(f"{full_key} unknown dependabot_major transition")
            elif hr < br:
                loosened.append(f"{full_key} loosened ({bval or 'review'} -> {hval or 'review'})")
            elif hr > br:
                tightened = True
            continue

        if key == "merge_deploys_urgency":
            br = _DEPLOY_URGENCY_RANK.get(str(bval).strip().lower() if in_base else "immediate")
            hr = _DEPLOY_URGENCY_RANK.get(str(hval).strip().lower() if in_head else "immediate")
            if br is None or hr is None:
                uncertain.append(f"{full_key} unknown merge_deploys_urgency transition")
            elif hr < br:
                loosened.append(f"{full_key} loosened ({bval or 'immediate'} -> {hval or 'immediate'})")
            elif hr > br:
                tightened = True
            continue

        if key == "blocking_severity":
            br = _SEVERITY_RANK.get(str(bval).upper() if in_base else "P2")
            hr = _SEVERITY_RANK.get(str(hval).upper() if in_head else "P2")
            if br is None or hr is None:
                uncertain.append(f"{full_key} unknown severity")
            elif hr < br:
                loosened.append(f"{full_key} loosened ({bval or 'P2'} -> {hval or 'P2'})")
            elif hr > br:
                tightened = True
            continue

        if key == "blocking_severity_by_tier":
            if (in_base and not isinstance(bval, dict)) or (in_head and not isinstance(hval, dict)):
                uncertain.append(f"{full_key} must be an object")
                continue
            bmap = bval or {}
            hmap = hval or {}
            for tier_k in sorted(set(bmap.keys()) | set(hmap.keys())):
                if tier_k not in ("R0", "R1", "R2"):
                    uncertain.append(f"{full_key}.{tier_k} unknown tier")
                    continue
                if tier_k in bmap and tier_k not in hmap:
                    loosened.append(f"{full_key}.{tier_k} removed")
                    continue
                br = _SEVERITY_RANK.get(str(bmap.get(tier_k, "P1" if tier_k in ("R0", "R1") else "P2")).upper())
                hr = _SEVERITY_RANK.get(str(hmap.get(tier_k)).upper())
                if br is None or hr is None:
                    uncertain.append(f"{full_key}.{tier_k} invalid severity")
                elif hr < br:
                    loosened.append(f"{full_key}.{tier_k} loosened")
                elif hr > br:
                    tightened = True
            continue

        if key in _STRICTER_WHEN_TRUE_DEFAULTS:
            default_v = _STRICTER_WHEN_TRUE_DEFAULTS[key]
            bv = bval if in_base else default_v
            hv = hval if in_head else default_v
            if not isinstance(bv, bool) or not isinstance(hv, bool):
                uncertain.append(f"{full_key} non-boolean value")
            elif bv and not hv:
                loosened.append(f"{full_key} disabled (true -> false)")
            elif not bv and hv:
                tightened = True
            continue

        if key in _STRICTER_WHEN_FALSE_DEFAULTS:
            default_v = _STRICTER_WHEN_FALSE_DEFAULTS[key]
            bv = bval if in_base else default_v
            hv = hval if in_head else default_v
            if not isinstance(bv, bool) or not isinstance(hv, bool):
                uncertain.append(f"{full_key} non-boolean value")
            elif not bv and hv:
                loosened.append(f"{full_key} enabled (false -> true)")
            elif bv and not hv:
                tightened = True
            continue

        if key in _PROTECTED_LIST_KEYS:
            if (in_base and not isinstance(bval, list)) or (in_head and not isinstance(hval, list)):
                uncertain.append(f"{full_key} non-list value")
                continue
            bset = {str(x) for x in (bval or [])}
            hset = {str(x) for x in (hval or [])}
            removed_items = bset - hset
            if removed_items:
                loosened.append(f"{full_key} removed entries: {', '.join(sorted(removed_items)[:3])}")
            elif hset - bset:
                tightened = True
            continue

        if key in _EXEMPTION_LIST_KEYS:
            if (in_base and not isinstance(bval, list)) or (in_head and not isinstance(hval, list)):
                uncertain.append(f"{full_key} non-list value")
                continue
            bset = {str(x) for x in (bval or [])}
            hset = {str(x) for x in (hval or [])}
            added_items = hset - bset
            if added_items:
                loosened.append(f"{full_key} added entries: {', '.join(sorted(added_items)[:3])}")
            elif bset - hset:
                tightened = True
            continue

        if key in _UPPER_BOUND_NUM_DEFAULTS:
            default_n = _UPPER_BOUND_NUM_DEFAULTS[key]
            bv = bval if in_base else default_n
            hv = hval if in_head else default_n
            if isinstance(bv, bool) or isinstance(hv, bool) or not isinstance(bv, (int, float)) or not isinstance(hv, (int, float)):
                uncertain.append(f"{full_key} non-numeric value")
                continue
            if key == "max_fix_rounds":
                # 0 disables the round cap (loosest possible); Autoland truncates with int().
                beff = float("inf") if abs(bv) < 1 else float(bv)
                heff = float("inf") if abs(hv) < 1 else float(hv)
            else:
                if bv <= 0 or hv <= 0:
                    uncertain.append(f"{full_key} non-positive bound")
                    continue
                beff, heff = float(bv), float(hv)
            if heff > beff:
                loosened.append(f"{full_key} cap raised ({bv} -> {hv})")
            elif heff < beff:
                tightened = True
            continue

        if key in _LOWER_BOUND_NUM_DEFAULTS:
            default_n = _LOWER_BOUND_NUM_DEFAULTS[key]
            bv = bval if in_base else default_n
            hv = hval if in_head else default_n
            if isinstance(bv, bool) or isinstance(hv, bool) or not isinstance(bv, (int, float)) or not isinstance(hv, (int, float)) or bv < 0 or hv < 0:
                uncertain.append(f"{full_key} invalid numeric value")
            elif hv < bv:
                loosened.append(f"{full_key} lowered ({bv} -> {hv})")
            elif hv > bv:
                tightened = True
            continue

        uncertain.append(f"{full_key} modified (not provably tightening-only)")

    return tightened, loosened, uncertain


def analyze_policy_json_change(base_obj: Any, head_obj: Any) -> tuple[str, list[str]]:
    """Classify a governance JSON policy change as 'tighten', 'noop', 'loosen', or 'uncertain'."""
    if not isinstance(base_obj, dict) or not isinstance(head_obj, dict):
        return "uncertain", ["missing or non-object base/head policy JSON"]
    tightened, loosened, uncertain = _compare_policy_dicts(base_obj, head_obj)
    if loosened:
        return "loosen", loosened
    if uncertain:
        return "uncertain", uncertain
    return ("tighten" if tightened else "noop"), []


def _parse_codeowners(text: str) -> list[tuple[str, set[str]]] | None:
    rules: list[tuple[str, set[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if not parts:
            continue
        pattern = parts[0]
        owners = set(parts[1:])
        rules.append((pattern, owners))
    return rules


def _pattern_could_override(narrow: str, broad: str) -> bool:
    if broad == "*":
        return True
    b = broad.lstrip("/").rstrip("/")
    n = narrow.lstrip("/").rstrip("/")
    return n == b or n.startswith(b + "/") or "*" in broad or "*" in narrow


def _is_removed_exact_path(pattern: str, removed_paths: set[str]) -> bool:
    if not removed_paths or any(ch in pattern for ch in "*?[") or pattern.endswith("/"):
        return False
    return pattern.lstrip("/") in removed_paths


def analyze_codeowners_change(
    base_text: str | None,
    head_text: str | None,
    *,
    removed_files: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[str, list[str]]:
    """Classify a CODEOWNERS change; accounts for last-match-wins and ownerless exemptions."""
    if not isinstance(base_text, str) or not isinstance(head_text, str):
        return "uncertain", ["missing base or head CODEOWNERS content"]
    base_rules = _parse_codeowners(base_text)
    head_rules = _parse_codeowners(head_text)
    if base_rules is None or head_rules is None:
        return "uncertain", ["unparsable CODEOWNERS syntax"]
    if base_rules == head_rules:
        return "noop", []
    removed_paths = {str(p).lstrip("/") for p in (removed_files or ()) if str(p).strip()}
    base_by_pattern: dict[str, set[str]] = {}
    for pat, owners in base_rules:
        base_by_pattern[pat] = set(owners)
    head_by_pattern: dict[str, set[str]] = {}
    for pat, owners in head_rules:
        head_by_pattern[pat] = set(owners)

    for pat, old_owners in base_by_pattern.items():
        if pat not in head_by_pattern:
            if not old_owners or _is_removed_exact_path(pat, removed_paths):
                continue
            return "loosen", [f"CODEOWNERS removed pattern `{pat}`"]
        removed_owners = old_owners - head_by_pattern[pat]
        if removed_owners:
            return "loosen", [f"CODEOWNERS removed owner(s) from `{pat}`"]

    # Last matching rule wins in CODEOWNERS: a newly added rule must retain all owners
    # of any broader existing rule it could override.
    for pat, new_owners in head_rules:
        if pat not in base_by_pattern:
            for bpat, bowners in base_rules:
                if _pattern_could_override(pat, bpat) and not bowners.issubset(new_owners):
                    return "loosen", [f"CODEOWNERS new rule `{pat}` could override `{bpat}` without retaining existing owners"]
    return "tighten", []


def analyze_governance_doc_change(patch: str, status: str) -> tuple[str, list[str]]:
    """Check whether a governance doc change stays docs-only without loosening rules."""
    if status not in ("modified", "added"):
        return "loosen", [f"governance doc {status}"]
    added, removed = _split_patch_lines(patch)
    for ln in added:
        if GOVERNANCE_DOC_LOOSEN_ADDED_RE.search(ln):
            return "loosen", ["governance doc adds rule-bypass/waiver wording"]
    for ln in removed:
        if GOVERNANCE_DOC_LOOSEN_REMOVED_RE.search(ln):
            return "loosen", ["governance doc removes mandatory rule wording"]
    return "docs", []


def analyze_security_config_change(path: str, patch: str, status: str) -> tuple[str, list[str]]:
    """Check .gitleaks.toml or .pre-commit-config.yaml for rule loosening vs tightening/version pin."""
    if status not in ("modified", "added"):
        return "loosen", [f"{path} {status}"]
    added, removed = _split_patch_lines(patch)
    if path == ".gitleaks.toml":
        if any(re.search(r"\b(?:allowlist|paths|regexes|stopwords|commits)\b", ln, re.I) for ln in added):
            return "loosen", [".gitleaks.toml adds allowlist/exemption entries"]
        if removed:
            return "loosen", [".gitleaks.toml removes or modifies existing rules"]
        return "tighten", []
    # .pre-commit-config.yaml
    if any(re.search(r"\b(?:exclude|skip|stages)\b", ln, re.I) for ln in added):
        return "loosen", [".pre-commit-config.yaml adds exclusions/skips"]
    if removed:
        # Allow pure `rev:` bumps only when every removed line is a `rev:` paired with an added `rev:`.
        if len(removed) == len(added) and all(re.match(r"^\s*rev:\s*\S+", ln) for ln in removed + added):
            return "tighten", []
        return "loosen", [".pre-commit-config.yaml removes or alters existing hooks"]
    return "tighten", []


def _split_patch_lines(patch: str) -> tuple[list[str], list[str]]:
    added: list[str] = []
    removed: list[str] = []
    in_hunk = False
    for raw in (patch or "").splitlines():
        if raw.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk and (raw.startswith("+++ ") or raw.startswith("--- ")):
            continue
        if raw.startswith("+"):
            added.append(raw[1:])
        elif raw.startswith("-"):
            removed.append(raw[1:])
    return added, removed


def _patch_is_complete(file_obj: dict) -> bool:
    adds = file_obj.get("additions")
    dels = file_obj.get("deletions")
    status = file_obj.get("status") or ""
    patch = file_obj.get("patch")
    if not isinstance(adds, int) or not isinstance(dels, int) or adds < 0 or dels < 0:
        return False
    if adds == 0 and dels == 0:
        if status == "renamed":
            return True
        fname = (file_obj.get("filename") or "").lower()
        if fname.endswith(SAFE_BINARY_EXTS) and status in ("added", "modified", "removed"):
            return True
        return isinstance(patch, str)
    if not isinstance(patch, str) or not patch:
        return False
    p_adds, p_dels = _split_patch_lines(patch)
    return len(p_adds) == adds and len(p_dels) == dels


def _bump_tier(cur: str, new: str) -> str:
    return new if TIER_ORDER[new] > TIER_ORDER[cur] else cur


def _is_governance_path(path: str) -> bool:
    return any(_matches_rule(path, p) for p in GOVERNANCE_PATHS) or bool(
        GOVERNANCE_DOC_PATH_RE.match(path)
        or GOVERNANCE_POLICY_JSON_RE.match(path)
        or CODEOWNERS_PATH_RE.match(path)
        or SECURITY_CONFIG_PATH_RE.match(path)
        or GOVERNANCE_CODE_PATH_RE.match(path)
    )


# ---- Docs-only / tests-only tier downgrade ---------------------------------
# Only ever lowers a RED that came purely from repo-level reasons (coordinator
# repo, merge_deploys) to YELLOW. Never raises a tier, never touches a PR that
# any file-level rule already marked RED, and never applies to uncertain results.
DOC_ONLY_EXCLUDED_RE = re.compile(
    r"(?:^|/)(?:AGENTS|CLAUDE|GEMINI)\.md$|^\.github/|^governance/|^pr-governance/|"
    r"(?:^|/)policy[^/]*\.json$|(?:^|/)CODEOWNERS$",
    re.I,
)
_DOWNGRADE_REPO_CATEGORIES = frozenset({"coordinator_self", "production_deploy", "static_site_deploy"})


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


def downgrade_kind(repo: str, pol: dict | None, pr_files: list[dict]) -> str | None:
    """Return "docs" / "tests" when the PR qualifies for a RED->YELLOW downgrade, else None.

    1. Any protected path (old or new) disqualifies the whole PR, before either branch.
    2. In a funds-path repo no test-related file is ever downgraded, wherever it lives.
    3. All files docs, or all files tests; a mixed PR keeps its tier.
    4. Tests-only additionally needs an additions-only diff (no deleted lines, no deleted/renamed files).
    """
    pol = pol or {}
    extra_red = [str(p) for p in (list(pol.get("red_paths") or []) + list(pol.get("owner_paths") or [])
                                  + list(pol.get("_owner_approval_paths") or [])) if str(p).strip()]
    paths_all = [p for f in pr_files for p in (str(f.get("filename") or ""), str(f.get("previous_filename") or "")) if p]
    if not paths_all or any(is_protected_path(p, extra_red) for p in paths_all):
        return None
    funds = is_funds_path_repo(repo, pol)
    if funds and any(is_test_related_path(p) for p in paths_all):
        return None
    if all(is_docs_only_path(p) for p in paths_all):
        return "docs"
    if funds:
        return None
    for f in pr_files:
        fname = str(f.get("filename") or "")
        patch = f.get("patch")
        if (
            not is_test_related_path(fname) or _is_md_or_docs(fname) and fname.lower().endswith(".md")
            or f.get("previous_filename") or str(f.get("status") or "") not in ("added", "modified")
            or matches_unattended_funds_deny_list(fname)
            or f.get("deletions") != 0 or not isinstance(patch, str)
            or _split_patch_lines(patch)[1]
        ):
            return None
    return "tests"


def classify_pr_tier(
    *,
    repo: str,
    pr: dict,
    pr_files: list[dict] | None,
    pol: dict,
    statuses: dict | None = None,
    comments: list[dict] | None = None,
    builder_login: str = "cgl-agent-builder",
    owner_login: str = "",
    autofix_login: str = "agentops-autofix",
    push_activity: list[dict] | None = None,
    pr_commit_shas: set[str] | list[str] | tuple[str, ...] | None = None,
    is_coordinator_repo: bool = False,
    dependabot_kind: str | None = None,
    base_contents: dict[str, str | None] | None = None,
    head_contents: dict[str, str | None] | None = None,
    verify_sha_targets_fn=None,
    allowlisted_gate_sync_ok: bool = False,
) -> dict:
    """Classify a PR into RED / YELLOW / GREEN from governance-native paths and diffs.

    Defaults to RED whenever classification is uncertain.
    """
    base_contents = base_contents or {}
    head_contents = head_contents or {}
    statuses = statuses or {}
    trusted_actions = tuple(pol.get("trusted_actions") or DEFAULT_TRUSTED_ACTIONS)
    is_unattended, unattended_signals = detect_unattended_agent(
        pr,
        comments=comments,
        builder_login=builder_login,
        autofix_login=autofix_login,
        pol=pol,
        push_activity=push_activity,
        pr_commit_shas=pr_commit_shas,
    )
    supervision_proof: dict | None = None

    tier = TIER_GREEN
    reasons: list[str] = []
    categories: set[str] = set()
    uncertain = False
    repo_level_done = False
    red_beyond_repo = False  # a RED mark raised after the repo-level checks (file or post-loop rule)

    def mark(level: str, reason: str, category: str, is_uncertain: bool = False) -> None:
        nonlocal tier, uncertain, red_beyond_repo
        if repo_level_done and level == TIER_RED:
            red_beyond_repo = True
        tier = _bump_tier(tier, level)
        if reason and reason not in reasons:
            reasons.append(reason)
        if category:
            categories.add(category)
        if is_uncertain:
            uncertain = True

    if is_coordinator_repo:
        mark(TIER_RED, "changes the coordinator itself; owner approval needed", "coordinator_self")
    if pol.get("merge_deploys"):
        if (
            str(pol.get("merge_deploys_urgency") or "").strip().lower() == URGENCY_DAILY_DIGEST
            and not is_funds_path_repo(repo, pol)
        ):
            mark(TIER_RED, "merging this static site publishes; owner approval batched in daily digest", "static_site_deploy")
        else:
            mark(TIER_RED, "merging this repository deploys; owner approval needed", "production_deploy")
    repo_level_done = True

    if not isinstance(pr_files, list) or not pr_files:
        mark(TIER_RED, "uncertain classification: missing PR file list", "uncertain", is_uncertain=True)
        return {
            "tier": tier,
            "urgency": URGENCY_IMMEDIATE,
            "reasons": reasons,
            "categories": sorted(categories),
            "uncertain": True,
            "unattended": is_unattended,
            "unattended_signals": unattended_signals,
        }

    expected_count = pr.get("changed_files")
    if isinstance(expected_count, int) and expected_count > 0 and len(pr_files) != expected_count:
        mark(
            TIER_RED,
            f"uncertain classification: truncated PR file list ({len(pr_files)}/{expected_count})",
            "uncertain",
            is_uncertain=True,
        )

    custom_owner_paths = [
        p for p in (pol.get("owner_paths") or []) if str(p).strip()
    ]
    custom_red_paths = [
        p for p in (
            list(pol.get("red_paths") or [])
            + list(pol.get("_owner_approval_paths") or [])
        )
        if str(p).strip()
    ]
    unattended_funds_paths = [
        p for p in (
            list(pol.get("funds_paths") or [])
            + list(pol.get("unattended_funds_deny_paths") or [])
        )
        if str(p).strip()
    ]

    for f in pr_files:
        fname = str(f.get("filename") or "")
        prev = str(f.get("previous_filename") or "")
        status = str(f.get("status") or "")
        paths = [p for p in (fname, prev) if p]
        if not fname:
            mark(TIER_RED, "uncertain classification: file entry missing filename", "uncertain", is_uncertain=True)
            continue

        if not _patch_is_complete(f):
            mark(TIER_RED, f"uncertain classification: incomplete diff patch for `{fname}`", "uncertain", is_uncertain=True)

        patch = str(f.get("patch") or "")
        added, removed = _split_patch_lines(patch)
        changed = added + removed
        is_doc = all(DOC_EXT_RE.search(p) for p in paths)

        # 1. Explicit repo/org always-red paths. Record custom owner_paths without
        # short-circuiting so urgent checks (money/trading, deploys, secrets/IAM,
        # rule loosening) ALWAYS run before urgency is decided.
        if any(_matches_rule(p, rule) for p in paths for rule in custom_red_paths):
            mark(TIER_RED, f"touches protected red path `{fname}`", "money_trading")
            continue
        if any(_matches_rule(p, rule) for p in paths for rule in custom_owner_paths):
            mark(TIER_RED, f"changes owner paths: {fname}", "owner_path")

        # 2. Always-RED money/trading controls (approval/frozen files, live switches, limits, risk tier).
        if any(APPROVAL_PATH_RE.search(_norm_path(p)) or APPROVAL_PATH_RE.search(p) for p in paths):
            mark(TIER_RED, f"touches approval/frozen policy file `{fname}`", "money_trading")
            continue
        if not is_doc and any(MONEY_TRADING_DIFF_RE.search(ln) for ln in changed):
            mark(TIER_RED, f"diff touches live switch, trading limit, or risk tier in `{fname}`", "money_trading")
            continue

        # 2b. Funds-path deny-list (AgentOps docs/ai-maintenance.md, PR #101):
        # GREEN requires positive GitHub-native push-activity proof + no unattended signal.
        if not is_doc and any(matches_unattended_funds_deny_list(p, unattended_funds_paths) for p in paths):
            if supervision_proof is None:
                sup_ok, sup_why, sup_actor = verify_supervised_push_proof(
                    pr, push_activity, builder_login=builder_login, owner_login=owner_login,
                    autofix_login=autofix_login, pol=pol, pr_commit_shas=pr_commit_shas,
                )
                supervision_proof = {"verified": sup_ok, "reason": sup_why, "actor": sup_actor}
            red_reason, red_ambig = _evaluate_funds_path_guard(
                fname, is_unattended=is_unattended, unattended_signals=unattended_signals,
                supervision_proof=supervision_proof,
            )
            if red_reason:
                mark(TIER_RED, red_reason, "money_trading", is_uncertain=red_ambig)
                continue

        # 3. Production deploy files and workflows.
        if any(DEPLOY_WORKFLOW_PATH_RE.match(p) or DEPLOY_PATH_RE.search(_norm_path(p)) for p in paths):
            mark(TIER_RED, f"touches production deploy/infra path `{fname}`", "production_deploy")
            continue

        # 4. Secrets / IAM paths and diff constructs.
        if any(SECRETS_IAM_PATH_RE.search(_norm_path(p)) for p in paths):
            mark(TIER_RED, f"touches secrets/IAM/auth path `{fname}`", "secrets_iam")
            continue
        if not is_doc and any(SECRETS_IAM_DIFF_RE.search(ln) for ln in changed):
            mark(TIER_RED, f"diff touches secrets/IAM/OIDC in `{fname}`", "secrets_iam")
            continue

        # 5. Safety bypasses / test weakening anywhere.
        if TEST_PATH_RE.search(fname) and any(TEST_SKIP_RE.search(ln) for ln in added):
            mark(TIER_RED, f"loosens test coverage (skip directive added in `{fname}`)", "rule_loosening")
            continue
        if not is_doc and any(SAFETY_BYPASS_RE.search(ln) for ln in added):
            mark(TIER_RED, f"loosens safety check (bypass/ignore directive added in `{fname}`)", "rule_loosening")
            continue

        # 6. Workflows (.github/workflows/*.yml).
        if any(WORKFLOW_PATH_RE.match(p) for p in paths):
            if status not in ("modified", "added") or prev:
                mark(TIER_RED, f"deletes or renames workflow `{fname}`", "rule_loosening")
                continue
            head_text = head_contents.get(fname)
            base_text = base_contents.get(fname)
            if is_deploy_workflow_content(head_text) or is_deploy_workflow_content(base_text):
                mark(TIER_RED, f"modifies production deploy workflow `{fname}`", "production_deploy")
                continue
            if not isinstance(head_text, str):
                mark(TIER_RED, f"uncertain classification: unable to read workflow `{fname}` at head", "uncertain", is_uncertain=True)
                continue
            full_lines = head_text.splitlines()
            if status == "modified":
                ok_sha, sha_pairs, sha_why = parse_pure_workflow_sha_patch(patch, full_lines)
                if ok_sha:
                    untrusted = [r for r, _ in sha_pairs if not is_trusted_action(r, trusted_actions)]
                    if untrusted:
                        mark(TIER_RED, f"workflow `{fname}` pins untrusted action(s): {', '.join(sorted(set(untrusted)))}", "workflow_untrusted_pin")
                        continue
                    if verify_sha_targets_fn is not None:
                        v_ok, v_why = verify_sha_targets_fn(sha_pairs)
                        if not v_ok:
                            mark(TIER_RED, f"workflow `{fname}` SHA pin verification failed: {v_why}", "workflow_unverified_pin")
                            continue
                    mark(TIER_YELLOW, f"SHA-only pin bump of trusted action(s) in `{fname}`", "trusted_action_sha_pin")
                    continue
                ok_ver, ver_sha_pairs, _ = is_workflow_version_bump_patch(patch, full_lines, trusted_actions)
                if ok_ver:
                    if ver_sha_pairs and verify_sha_targets_fn is not None:
                        v_ok, v_why = verify_sha_targets_fn(ver_sha_pairs)
                        if not v_ok:
                            mark(TIER_RED, f"workflow `{fname}` SHA pin verification failed: {v_why}", "workflow_unverified_pin")
                            continue
                    mark(TIER_YELLOW, f"workflow version bump in `{fname}`", "workflow_version_bump")
                    continue
                mark(TIER_RED, f"modifies workflow `{fname}` beyond trusted SHA/version pin bumps ({sha_why})", "workflow_edit")
                continue
            # status == "added": allow only strictly unprivileged read-only CI workflows as YELLOW.
            priv_why = privileged_workflow_reason(head_text)
            if priv_why:
                mark(TIER_RED, f"adds privileged workflow `{fname}` ({priv_why})", "workflow_edit")
                continue
            uses_repos = [
                ref.split("@", 1)[0].split("/", 2)[:2]
                for ref in _USES_RE.findall(head_text)
                if not ref.startswith("./") and not ref.startswith("docker://") and "@" in ref
            ]
            untrusted_added = [
                f"{parts[0]}/{parts[1]}" for parts in uses_repos
                if len(parts) == 2 and not is_trusted_action(f"{parts[0]}/{parts[1]}", trusted_actions)
            ]
            if untrusted_added:
                mark(TIER_RED, f"adds workflow `{fname}` referencing untrusted action(s)", "workflow_edit")
                continue
            mark(TIER_YELLOW, f"adds unprivileged read-only workflow `{fname}`", "governance_tighten")
            continue

        # 7. Governance files (policy JSON, CODEOWNERS, governance docs, security configs, gates).
        if any(_is_governance_path(p) for p in paths):
            if status not in ("modified", "added") or prev:
                mark(TIER_RED, f"deletes or renames governance file `{fname}`", "rule_loosening")
                continue
            if GOVERNANCE_DOC_PATH_RE.match(fname):
                verdict, doc_reasons = analyze_governance_doc_change(patch, status)
                if verdict == "docs":
                    mark(TIER_YELLOW, f"governance docs-only update in `{fname}`", "governance_docs")
                else:
                    mark(TIER_RED, "; ".join(doc_reasons) or f"loosens governance doc `{fname}`", "rule_loosening")
                continue
            if GOVERNANCE_POLICY_JSON_RE.match(fname):
                if status == "added":
                    mark(TIER_RED, f"uncertain classification: newly added policy `{fname}`", "uncertain", is_uncertain=True)
                    continue
                try:
                    base_obj = json.loads(base_contents[fname]) if isinstance(base_contents.get(fname), str) else None
                    head_obj = json.loads(head_contents[fname]) if isinstance(head_contents.get(fname), str) else None
                except ValueError:
                    base_obj, head_obj = None, None
                verdict, pol_reasons = analyze_policy_json_change(base_obj, head_obj)
                if verdict in ("tighten", "noop"):
                    mark(TIER_YELLOW, f"governance policy tightening in `{fname}`", "governance_tighten")
                elif verdict == "loosen":
                    mark(TIER_RED, f"loosens governance rule in `{fname}`: {'; '.join(pol_reasons)}", "rule_loosening")
                else:
                    mark(TIER_RED, f"uncertain governance change in `{fname}`: {'; '.join(pol_reasons)}", "uncertain", is_uncertain=True)
                continue
            if CODEOWNERS_PATH_RE.match(fname):
                removed_files = {
                    str(item.get("filename") or "")
                    for item in pr_files
                    if str(item.get("status") or "") == "removed"
                }
                verdict, co_reasons = analyze_codeowners_change(
                    base_contents.get(fname),
                    head_contents.get(fname),
                    removed_files=removed_files,
                )
                if verdict in ("tighten", "noop"):
                    mark(TIER_YELLOW, f"CODEOWNERS tightening in `{fname}`", "governance_tighten")
                elif verdict == "loosen":
                    mark(TIER_RED, f"loosens CODEOWNERS in `{fname}`: {'; '.join(co_reasons)}", "rule_loosening")
                else:
                    mark(TIER_RED, f"uncertain CODEOWNERS change in `{fname}`", "uncertain", is_uncertain=True)
                continue
            if SECURITY_CONFIG_PATH_RE.match(fname):
                verdict, sc_reasons = analyze_security_config_change(fname, patch, status)
                if verdict == "tighten":
                    mark(TIER_YELLOW, f"security config tightening/pin in `{fname}`", "governance_tighten")
                else:
                    mark(TIER_RED, f"loosens security config `{fname}`: {'; '.join(sc_reasons)}", "rule_loosening")
                continue
            if (fname == "governance/merge_gate.py" or GATE_SYNC_TEST_PATH_RE.match(fname)) and allowlisted_gate_sync_ok:
                mark(TIER_YELLOW, "allowlisted merge_gate.py sync", "governance_tighten")
                continue
            mark(TIER_RED, f"changes governance code/path `{fname}`", "governance_code")
            continue

        # 8. Ordinary code, ordinary docs, or Dependabot dependency updates -> GREEN.
        if dependabot_kind in set(pol.get("dependabot_auto", ["patch", "minor"])):
            categories.add("dependabot_patch_minor")
        elif is_doc:
            categories.add("ordinary_docs")
        else:
            categories.add("ordinary_code")

    # Mixing a workflow SHA/version bump with non-workflow files fails closed to RED so
    # code or config edits cannot piggyback on a pin-bump PR.
    if (categories & {"trusted_action_sha_pin", "workflow_version_bump"}) and any(
        not WORKFLOW_PATH_RE.match(str(f.get("filename") or "")) for f in pr_files
    ):
        mark(TIER_RED, "mixes workflow pin/version bump with non-workflow files", "workflow_mixed")

    # Dependabot major updates when policy asks the owner to decide stay RED.
    if dependabot_kind is not None and dependabot_kind not in set(pol.get("dependabot_auto", ["patch", "minor"])):
        if pol.get("dependabot_major") == "owner":
            mark(TIER_RED, f"Dependabot {dependabot_kind} update needs the owner", "dependabot_major")

    # Risk-gate explicit owner-only escalation (e.g. strict-repo R2 path or volume cap) fails closed to RED
    # if the PR wasn't already classified as RED or YELLOW.
    risk = statuses.get("risk-gate") or {}
    if risk.get("state") and risk.get("state") != "success":
        desc = str(risk.get("description") or "")
        if "needs owner-approved" in desc and "or agent-approved" not in desc and tier == TIER_GREEN:
            mark(TIER_RED, f"risk-gate: {desc}", "risk_gate_owner")

    # Docs-only / tests-only downgrade: RED caused solely by repo-level reasons becomes YELLOW.
    if (
        tier == TIER_RED
        and not uncertain
        and not red_beyond_repo
        and categories <= (_DOWNGRADE_REPO_CATEGORIES | {"ordinary_docs", "ordinary_code"})
    ):
        kind = downgrade_kind(repo, pol, pr_files)
        if kind:
            tier = TIER_YELLOW
            categories -= _DOWNGRADE_REPO_CATEGORIES
            categories.add(f"{kind}_only_downgrade")
            reasons.append(f"{kind}-only change; RED downgraded to YELLOW")

    # Quiet auto-merge (GREEN) for Dependabot pure trusted-action SHA pin bumps
    # on non-funds, non-deploy, non-coordinator repos.
    if (
        tier == TIER_YELLOW
        and not uncertain
        and not is_coordinator_repo
        and not pol.get("merge_deploys")
        and not is_funds_path_repo(repo, pol)
        and dependabot_kind is not None
        and dependabot_kind in set(pol.get("dependabot_auto", ["patch", "minor"]))
        and categories == {"trusted_action_sha_pin"}
    ):
        tier = TIER_GREEN
        categories = {"dependabot_patch_minor", "trusted_action_sha_pin"}
        reasons.append("Dependabot trusted-action SHA pin bump; downgraded to GREEN")

    if not reasons:
        if "dependabot_patch_minor" in categories:
            reasons.append("patch/minor dependency update")
        elif categories == {"ordinary_docs"}:
            reasons.append("ordinary docs change")
        else:
            reasons.append("ordinary code change")

    sorted_cats = sorted(categories)
    urgency = classify_red_urgency(
        tier,
        sorted_cats,
        reason="; ".join(reasons[:3]),
        uncertain=uncertain,
    )
    return {
        "tier": tier,
        "urgency": urgency,
        "reasons": reasons,
        "categories": sorted_cats,
        "uncertain": uncertain,
        "unattended": is_unattended,
        "unattended_signals": unattended_signals,
        "supervision_proof": supervision_proof,
    }
