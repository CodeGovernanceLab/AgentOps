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

# Re-exported: callers and tests import these from this module.
from gates.owner_scope import (
    approval_file, deletes_data, goes_live, grants_access, login_change, money_change, owner_rules, routine_change,
)
from gates.workflow_effect import workflow_reason
from gates.codeowners_change import (  # noqa: F401
    _is_removed_exact_path,
    _parse_codeowners,
    _pattern_could_override,
    analyze_codeowners_change,
)

# Re-exported: callers and tests import these from this module.
from gates.tier_patterns import (  # noqa: F401
    APPROVAL_PATH_RE,
    CODEOWNERS_PATH_RE,
    DEFAULT_TRUSTED_ACTIONS,
    DEPLOY_PATH_RE,
    DEPLOY_WORKFLOW_CONTENT_RE,
    DEPLOY_WORKFLOW_PATH_RE,
    DOC_EXT_RE,
    DOC_ONLY_EXCLUDED_RE,
    FUNDS_PATH_RE,
    GATE_SYNC_TEST_PATH_RE,
    GOVERNANCE_CODE_PATH_RE,
    GOVERNANCE_DOC_LOOSEN_ADDED_RE,
    GOVERNANCE_DOC_LOOSEN_REMOVED_RE,
    GOVERNANCE_DOC_PATH_RE,
    GOVERNANCE_PATHS,
    GOVERNANCE_POLICY_JSON_RE,
    MONEY_TRADING_DIFF_RE,
    SAFE_BINARY_EXTS,
    SAFETY_BYPASS_RE,
    SECURITY_CONFIG_PATH_RE,
    TEST_PATH_RE,
    TEST_SKIP_RE,
    UNATTENDED_FUNDS_DENY_RES,
    USES_SHA_LINE_RE,
    VERSION_COMMENT_RE,
    WORKFLOW_PATH_RE,
    _is_governance_path,
    _is_md_or_docs,
    _matches_rule,
    _norm_path,
    is_deploy_workflow_content,
    is_deploy_workflow_path,
    is_docs_only_path,
    is_funds_path_repo,
    is_protected_path,
    is_test_related_path,
    is_trusted_action,
    matches_unattended_funds_deny_list,
    privileged_workflow_reason,
)

TIER_GREEN = "GREEN"
TIER_YELLOW = "YELLOW"
TIER_RED = "RED"
TIER_ORDER = {TIER_GREEN: 0, TIER_YELLOW: 1, TIER_RED: 2}

URGENCY_IMMEDIATE = "immediate"
URGENCY_DAILY_DIGEST = "daily_digest"
URGENCY_NONE = "none"

URGENT_RED_CATEGORIES = frozenset({
    "money_trading",
    "secrets_iam", "data_deletion",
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
    builder_login: str = "agentops-builder",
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


def _signal_values(pol, key, defaults):
    return tuple(str(x).strip().lower() for x in pol.get(key) or defaults if str(x).strip())


def _pr_signals(pr, pol, autofix_login):
    authors = _unattended_author_keys(pol, autofix_login)
    branches = _signal_values(pol, "unattended_branch_prefixes", DEFAULT_UNATTENDED_BRANCH_PREFIXES)
    labels = _signal_values(pol, "unattended_labels", DEFAULT_UNATTENDED_LABELS)
    user = pr.get("user") or {}
    login = str(user.get("login") or "").strip()
    if user.get("type") == "Bot" and _norm_login_key(login) in authors:
        yield f"author:{login}"
    ref = str((pr.get("head") or {}).get("ref") or "").strip()
    if ref.lower().startswith(branches):
        yield f"branch:{ref}"
    for label in pr.get("labels") or []:
        name = str(label.get("name") if isinstance(label, dict) else label).strip()
        if name and name.lower() in labels:
            yield f"label:{name}"


def _claim_signals(comments, bots, prefixes, no_push_bot):
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        user = comment.get("user") or {}
        key = _norm_login_key(user.get("login"))
        if user.get("type") != "Bot" or key not in bots:
            continue
        body = str(comment.get("body") or "")
        if not body.startswith(_CLAIM_MARK) or " -->" not in body:
            continue
        payload = _json_or_none(body[len(_CLAIM_MARK):body.index(" -->")])
        agent = str((payload or {}).get("agent") or "").strip()
        if agent.lower().startswith(prefixes) and key != no_push_bot:
            yield f"claim:{agent}"


def detect_unattended_agent(
    pr: dict | None,
    comments: list[dict] | None = None,
    *,
    builder_login: str = "agentops-builder",
    autofix_login: str = "agentops-autofix",
    pol: dict | None = None,
    push_activity: list[dict] | None = None,
    pr_commit_shas: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, list[str]]:
    """Preserve signal order: bot author, branch, labels, then trusted claim comments."""
    pr = pr if isinstance(pr, dict) else {}
    pol = pol if isinstance(pol, dict) else {}
    signals = list(_pr_signals(pr, pol, autofix_login))
    prefixes = _signal_values(pol, "unattended_claim_prefixes", DEFAULT_UNATTENDED_CLAIM_PREFIXES)
    builder, autofix = _norm_login_key(builder_login), _norm_login_key(autofix_login)
    # Ignore a dedicated autofix App's no-op claim only with positive evidence
    # that no unattended actor pushed to this PR branch.
    no_push_bot = None
    if autofix and autofix != builder and not _autofix_bot_pushed_branch(
        pr, push_activity, autofix_login=autofix_login, pol=pol, pr_commit_shas=pr_commit_shas,
    ):
        no_push_bot = autofix
    signals.extend(_claim_signals(comments, {builder, autofix} - {""}, prefixes, no_push_bot))
    return bool(signals), list(dict.fromkeys(signals))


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


# ---- Policy JSON tightening vs loosening -----------------------------------

_MODE_RANK = {"local": 0, "report-only": 1, "enforce": 2}
_AI_REVIEW_RANK = {"advisory": 0, "block-severe": 1, "required": 2}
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
    "auto_rollback": False,
    "dependabot_template_exemption": False,
    "auto_pins": True,
    "auto_workflows": True,
}
# Without this list the gate sends every R2 change to the Owner, so a first list can narrow that.
_SCOPING_KEYS = frozenset({"owner_approval_paths"})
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
    "ai_review_wait_minutes": 30, "dependabot_min_age_days": 3,
    "ai_review_followup_wait_minutes": 5,
}


_RANKED_RULES = {
    "mode": (_MODE_RANK, ""),
    "ai_review": (_AI_REVIEW_RANK, "advisory"),
    "dependabot_major": (_DEP_MAJOR_RANK, "review"),
    "merge_deploys_urgency": (_DEPLOY_URGENCY_RANK, "immediate"),
    "blocking_severity": (_SEVERITY_RANK, "P2"),
}


def _compare_rank(key, path, base, head):
    ranks, default = _RANKED_RULES[key]
    before, after = base.get(key, default), head.get(key, default)

    def rank(value):
        text = str(value)
        if key == "merge_deploys_urgency":
            text = text.strip().lower()
        elif key == "blocking_severity":
            text = text.upper()
        return ranks.get(text)

    old, new = rank(before), rank(after)
    if old is None or new is None:
        what = "severity" if key == "blocking_severity" else f"{key} transition"
        return False, [], [f"{path} unknown {what}"]
    if new < old:
        return False, [f"{path} loosened ({before or default} -> {after or default})"], []
    return new > old, [], []


def _compare_thresholds(path, base, head):
    tightened, loosened, uncertain = False, [], []
    for tier in sorted(base.keys() | head.keys()):
        name = f"{path}.{tier}"
        if tier not in ("R0", "R1", "R2"):
            uncertain.append(f"{name} unknown tier")
        elif tier not in head:
            loosened.append(f"{name} removed")
        else:
            default = "P2" if tier == "R2" else "P1"
            old = _SEVERITY_RANK.get(str(base.get(tier, default)).upper())
            new = _SEVERITY_RANK.get(str(head[tier]).upper())
            if old is None or new is None:
                uncertain.append(f"{name} invalid severity")
            elif new < old:
                loosened.append(f"{name} loosened")
            elif new > old:
                tightened = True
    return tightened, loosened, uncertain


def _compare_switch(key, path, base, head):
    strict = key in _STRICTER_WHEN_TRUE_DEFAULTS
    default = (_STRICTER_WHEN_TRUE_DEFAULTS if strict else _STRICTER_WHEN_FALSE_DEFAULTS)[key]
    old, new = base.get(key, default), head.get(key, default)
    if not isinstance(old, bool) or not isinstance(new, bool):
        return False, [], [f"{path} non-boolean value"]
    if old != new and old == strict:
        change = "disabled (true -> false)" if strict else "enabled (false -> true)"
        return False, [f"{path} {change}"], []
    return old != new, [], []


def _compare_lists(key, path, base, head):
    protected = key in _PROTECTED_LIST_KEYS
    before, after = base.get(key, []), head.get(key, [])
    scope_changed = key in _SCOPING_KEYS and (key in base) != (key in head)
    if scope_changed or not isinstance(before, list) or not isinstance(after, list):
        why = "added, removed, or not a list" if protected else "non-list value"
        return False, [], [f"{path} {why}"]
    old, new = set(map(str, before)), set(map(str, after))
    weaker = old - new if protected else new - old
    if weaker:
        action = "removed" if protected else "added"
        return False, [f"{path} {action} entries: {', '.join(sorted(weaker)[:3])}"], []
    return old != new, [], []


def _compare_bound(key, path, base, head):
    cap = key in _UPPER_BOUND_NUM_DEFAULTS
    default = (_UPPER_BOUND_NUM_DEFAULTS if cap else _LOWER_BOUND_NUM_DEFAULTS)[key]
    old, new = base.get(key, default), head.get(key, default)
    numeric = all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (old, new))
    if not cap:
        if not numeric or old < 0 or new < 0:
            return False, [], [f"{path} invalid numeric value"]
        return new > old, [f"{path} lowered ({old} -> {new})"] if new < old else [], []
    if not numeric:
        return False, [], [f"{path} non-numeric value"]
    if key == "max_fix_rounds":
        # Autoland truncates with int(). Zero disables the round cap.
        before, after = (float("inf") if abs(x) < 1 else float(x) for x in (old, new))
    elif old <= 0 or new <= 0:
        return False, [], [f"{path} non-positive bound"]
    else:
        before, after = float(old), float(new)
    return after < before, [f"{path} cap raised ({old} -> {new})"] if after > before else [], []


def _compare_rule(key, path, base, head):
    if key in ("autoland", "stuck", "blocking_severity_by_tier"):
        old, new = base.get(key, {}), head.get(key, {})
        thresholds = key == "blocking_severity_by_tier"
        if not isinstance(old, dict) or not isinstance(new, dict):
            why = "must be an object" if thresholds else "type changed"
            return False, [], [f"{path} {why}"]
        if thresholds:
            return _compare_thresholds(path, old, new)
        return _compare_policy_dicts(old, new, path)
    if key in _RANKED_RULES:
        return _compare_rank(key, path, base, head)
    if key in _STRICTER_WHEN_TRUE_DEFAULTS or key in _STRICTER_WHEN_FALSE_DEFAULTS:
        return _compare_switch(key, path, base, head)
    if key in _PROTECTED_LIST_KEYS or key in _EXEMPTION_LIST_KEYS:
        return _compare_lists(key, path, base, head)
    if key in _UPPER_BOUND_NUM_DEFAULTS or key in _LOWER_BOUND_NUM_DEFAULTS:
        return _compare_bound(key, path, base, head)
    return False, [], [f"{path} modified (not provably tightening-only)"]


def _compare_policy_dicts(base: dict, head: dict, prefix: str = "") -> tuple[bool, list[str], list[str]]:
    """Return (tightened_any, loosen_reasons, uncertain_reasons) in sorted key order."""
    tightened, loosened, uncertain = False, [], []
    for key in sorted(base.keys() | head.keys()):
        if key in base and key in head and base[key] == head[key]:
            continue
        path = f"{prefix}.{key}" if prefix else key
        stricter, weaker, unknown = _compare_rule(key, path, base, head)
        tightened |= stricter
        loosened.extend(weaker)
        uncertain.extend(unknown)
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


def analyze_governance_doc_change(patch: str, status: str) -> tuple[str, list[str]]:
    """Check whether a governance doc change stays docs-only without loosening rules."""
    if status not in ("modified", "added"):
        return "loosen", [f"governance doc {status}"]
    added, removed = _split_patch_lines(patch)
    for ln in added:
        if GOVERNANCE_DOC_LOOSEN_ADDED_RE.search(ln):
            return "loosen", ["governance doc adds rule-bypass/waiver wording"]
    lost, kept = (sum(bool(GOVERNANCE_DOC_LOOSEN_REMOVED_RE.search(ln)) for ln in lines) for lines in (removed, added))
    if lost > kept:
        return "loosen", ["governance doc removes a prohibition"]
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


EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"  # git's name for the content of an empty file


def _no_lines_to_show(file_obj: dict, status: str) -> bool:
    """True for a rename, a picture or a new empty file: GitHub sends no patch for them."""
    if status == "renamed" or status == "added" and file_obj.get("sha") == EMPTY_BLOB:
        return True
    return status in ("added", "modified", "removed") and (file_obj.get("filename") or "").lower().endswith(SAFE_BINARY_EXTS)


def _patch_is_complete(file_obj: dict) -> bool:
    adds = file_obj.get("additions")
    dels = file_obj.get("deletions")
    status = file_obj.get("status") or ""
    patch = file_obj.get("patch")
    if not isinstance(adds, int) or not isinstance(dels, int) or adds < 0 or dels < 0:
        return False
    if adds == 0 and dels == 0:
        return _no_lines_to_show(file_obj, status) or isinstance(patch, str)
    if not isinstance(patch, str) or not patch:
        return False
    p_adds, p_dels = _split_patch_lines(patch)
    return len(p_adds) == adds and len(p_dels) == dels


def _bump_tier(cur: str, new: str) -> str:
    return new if TIER_ORDER[new] > TIER_ORDER[cur] else cur


# ---- Docs-only / tests-only tier downgrade ---------------------------------
# Only ever lowers a RED that came purely from repo-level reasons (coordinator
# repo, merge_deploys) to YELLOW. Never raises a tier, never touches a PR that
# any file-level rule already marked RED, and never applies to uncertain results.
_DOWNGRADE_REPO_CATEGORIES = frozenset({"coordinator_self", "production_deploy", "static_site_deploy"})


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


def _json_or_none(text: Any) -> Any:
    try:
        return json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None


class _Classification:
    """Accumulate ordered reasons and the highest tier for one pull request."""

    def __init__(self, repo, pol, files, unattended, signals, dependabot_kind, verify_fn, proof_fn):
        self.repo, self.pol, self.files = repo, pol, files
        self.funds = is_funds_path_repo(repo, pol)
        self.trusted = (*(pol.get("trusted_actions") or DEFAULT_TRUSTED_ACTIONS), f"{repo.split('/')[0]}/*")
        self.verify_fn, self.proof_fn = verify_fn, proof_fn
        self.unattended, self.signals = unattended, signals
        self.dependabot_kind = dependabot_kind
        self.proof = None
        self.tier = TIER_GREEN
        self.reasons: list[str] = []
        self.categories: set[str] = set()
        self.uncertain = self.red_beyond_repo = False

    def mark(self, level, reason, category, *, uncertain=False, repo_level=False):
        if level == TIER_RED and not repo_level:
            self.red_beyond_repo = True
        self.tier = _bump_tier(self.tier, level)
        if reason and reason not in self.reasons:
            self.reasons.append(reason)
        if category:
            self.categories.add(category)
        self.uncertain |= uncertain

    def repository(self, coordinator):
        if coordinator:
            self.mark(TIER_RED, "changes the coordinator itself; owner approval needed", "coordinator_self", repo_level=True)
        if goes_live(self.pol, self.files):
            if str(self.pol.get("merge_deploys_urgency") or "").strip().lower() == URGENCY_DAILY_DIGEST and not self.funds:
                self.mark(TIER_RED, "merging this static site publishes; owner approval batched in daily digest",
                          "static_site_deploy", repo_level=True)
            else:
                self.mark(TIER_RED, "merging this repository deploys; owner approval needed", "production_deploy", repo_level=True)

    def check_files(self, pr, base, head, overrides_path, gate_sync):
        expected = pr.get("changed_files")
        if isinstance(expected, int) and expected > 0 and len(self.files) != expected:
            self.mark(TIER_RED, f"uncertain classification: truncated PR file list ({len(self.files)}/{expected})",
                      "uncertain", uncertain=True)

        def rules(*keys):
            return [p for key in keys for p in self.pol.get(key) or [] if str(p).strip()]

        self.owner_paths = rules("owner_paths")
        self.red_paths = rules("red_paths")
        self.funds_paths = rules("funds_paths", "unattended_funds_deny_paths")
        for file in self.files:
            name = str(file.get("filename") or "")
            if not name:
                self.mark(TIER_RED, "uncertain classification: file entry missing filename", "uncertain", uncertain=True)
                continue
            if (self.funds or file.get("status") != "removed") and not _patch_is_complete(file):  # a deletion: only its path counts
                self.mark(TIER_RED, f"uncertain classification: incomplete diff patch for `{name}`", "uncertain", uncertain=True)
            self.check_file(file, name, base.get(name), head.get(name), overrides_path, gate_sync)

    def check_file(self, file, name, base, head, overrides_path, gate_sync):
        previous = str(file.get("previous_filename") or "")
        paths = [name, previous] if previous else [name]
        status = str(file.get("status") or "")
        patch = str(file.get("patch") or "")
        added, removed = _split_patch_lines(patch)
        changed = added + removed
        doc = all(DOC_EXT_RE.search(p) for p in paths)
        if not doc and deletes_data(paths, added):
            return self.mark(TIER_RED, f"deletes stored data in `{name}`", "data_deletion")
        routine = routine_change(self.repo, self.pol, file, base, head, trusted=self.trusted,
                                 verify_fn=self.verify_fn, overrides_path=overrides_path)
        if routine:
            return self.mark(TIER_YELLOW, *routine)
        if self.protected(paths, changed, doc):
            return
        if any(WORKFLOW_PATH_RE.match(p) for p in paths):
            return self.workflow(file, name, base, head)
        if self.access_or_bypass(paths, status, added, changed, doc):
            return
        if any(_is_governance_path(p) for p in paths):
            return self.governance(name, previous, status, patch, base, head, gate_sync)
        if self.dependabot_kind in set(self.pol.get("dependabot_auto", ["patch", "minor"])):
            self.categories.add("dependabot_patch_minor")
        else:
            self.categories.add("ordinary_docs" if doc else "ordinary_code")

    def protected(self, paths, changed, doc):
        name = paths[0]
        if any(_matches_rule(p, rule) for p in paths for rule in (*self.red_paths, *owner_rules(self.pol, p))):
            self.mark(TIER_RED, f"touches protected red path `{name}`", "money_trading")
            return True
        # Owner paths alone must not short-circuit the checks that determine urgency.
        if any(_matches_rule(p, rule) for p in paths for rule in self.owner_paths):
            self.mark(TIER_RED, f"changes owner paths: {name}", "owner_path")
        if self.funds and approval_file(paths):
            self.mark(TIER_RED, f"touches approval/frozen policy file `{name}`", "money_trading")
            return True
        if self.funds and not doc and money_change(paths, changed):
            self.mark(TIER_RED, f"diff touches live switch, trading limit, or risk tier in `{name}`", "money_trading")
            return True
        if doc or not any(self.requires_proof(p) for p in paths):
            return False
        if self.proof is None:
            ok, why, actor = self.proof_fn()
            self.proof = {"verified": ok, "reason": why, "actor": actor}
        reason, ambiguous = _evaluate_funds_path_guard(
            name, is_unattended=self.unattended, unattended_signals=self.signals, supervision_proof=self.proof)
        if reason:
            self.mark(TIER_RED, reason, "money_trading", uncertain=ambiguous)
        return bool(reason)

    def requires_proof(self, path):
        # Workflows have their own effect check unless explicitly listed.
        if WORKFLOW_PATH_RE.match(path):
            return any(_matches_rule(path, rule) for rule in self.funds_paths)
        return matches_unattended_funds_deny_list(path, self.funds_paths)

    def workflow(self, file, name, base, head):
        found = workflow_reason(file, base, head, funds=self.funds, trusted=self.trusted, verify_fn=self.verify_fn)
        if not found and (self.pol.get("auto_workflows", True) is not True or self.pol.get("auto_pins", True) is not True):
            found = f"changes workflow `{name}`, which this repository reserves for the Owner", "workflow_edit"
        if found:
            self.mark(TIER_RED, *found, uncertain=found[1] == "uncertain")
        else:
            self.mark(TIER_YELLOW, f"workflow change without new access in `{name}`", "workflow_routine")

    def access_or_bypass(self, paths, status, added, changed, doc):
        name = paths[0]
        if what := grants_access(paths, added, status) or (login_change(paths, changed) if self.funds else ""):
            self.mark(TIER_RED, f"{what} `{name}`", "secrets_iam")
        elif self.funds and any(DEPLOY_PATH_RE.search(_norm_path(p)) for p in paths):
            self.mark(TIER_RED, f"touches production deploy/infra path `{name}`", "production_deploy")
        elif TEST_PATH_RE.search(name) and any(TEST_SKIP_RE.search(ln) for ln in added):
            self.mark(TIER_RED, f"loosens test coverage (skip directive added in `{name}`)", "rule_loosening")
        elif not doc and any(SAFETY_BYPASS_RE.search(ln) for ln in added):
            self.mark(TIER_RED, f"loosens safety check (bypass/ignore directive added in `{name}`)", "rule_loosening")
        else:
            return False
        return True

    def governance(self, name, previous, status, patch, base, head, gate_sync):
        if status not in ("modified", "added") or previous:
            self.mark(TIER_RED, f"deletes or renames governance file `{name}`", "rule_loosening")
        elif GOVERNANCE_DOC_PATH_RE.match(name):
            verdict, reasons = analyze_governance_doc_change(patch, status)
            if verdict == "docs":
                self.mark(TIER_YELLOW, f"governance docs-only update in `{name}`", "governance_docs")
            else:
                self.mark(TIER_RED, "; ".join(reasons) or f"loosens governance doc `{name}`", "rule_loosening")
        elif GOVERNANCE_POLICY_JSON_RE.match(name):
            self.policy_change(name, status, base, head)
        elif CODEOWNERS_PATH_RE.match(name):
            self.codeowners(name, base, head)
        elif SECURITY_CONFIG_PATH_RE.match(name):
            verdict, reasons = analyze_security_config_change(name, patch, status)
            if verdict == "tighten":
                self.mark(TIER_YELLOW, f"security config tightening/pin in `{name}`", "governance_tighten")
            else:
                self.mark(TIER_RED, f"loosens security config `{name}`: {'; '.join(reasons)}", "rule_loosening")
        elif (name == "governance/merge_gate.py" or GATE_SYNC_TEST_PATH_RE.match(name)) and gate_sync:
            self.mark(TIER_YELLOW, "allowlisted merge_gate.py sync", "governance_tighten")
        else:
            self.mark(TIER_RED, f"changes governance code/path `{name}`", "governance_code")

    def policy_change(self, name, status, base, head):
        if status == "added":
            return self.mark(TIER_RED, f"uncertain classification: newly added policy `{name}`", "uncertain", uncertain=True)
        verdict, reasons = analyze_policy_json_change(_json_or_none(base), _json_or_none(head))
        if verdict in ("tighten", "noop"):
            self.mark(TIER_YELLOW, f"governance policy tightening in `{name}`", "governance_tighten")
        elif verdict == "loosen":
            self.mark(TIER_RED, f"loosens governance rule in `{name}`: {'; '.join(reasons)}", "rule_loosening")
        else:
            self.mark(TIER_RED, f"uncertain governance change in `{name}`: {'; '.join(reasons)}", "uncertain", uncertain=True)

    def codeowners(self, name, base, head):
        removed = {str(f.get("filename") or "") for f in self.files if str(f.get("status") or "") == "removed"}
        verdict, reasons = analyze_codeowners_change(base, head, removed_files=removed)
        if verdict in ("tighten", "noop"):
            self.mark(TIER_YELLOW, f"CODEOWNERS tightening in `{name}`", "governance_tighten")
        elif verdict == "loosen":
            self.mark(TIER_RED, f"loosens CODEOWNERS in `{name}`: {'; '.join(reasons)}", "rule_loosening")
        else:
            self.mark(TIER_RED, f"uncertain CODEOWNERS change in `{name}`", "uncertain", uncertain=True)

    def final_checks(self, statuses, coordinator):
        kind = self.dependabot_kind
        auto = kind is not None and kind in set(self.pol.get("dependabot_auto", ["patch", "minor"]))
        if kind is not None and not auto and self.pol.get("dependabot_major") == "owner":
            self.mark(TIER_RED, f"Dependabot {kind} update needs the owner", "dependabot_major")
        self.check_risk_gate(statuses)
        self.downgrade(coordinator, auto)
        if not self.reasons:
            if "dependabot_patch_minor" in self.categories:
                self.reasons.append("patch/minor dependency update")
            else:
                self.reasons.append("ordinary docs change" if self.categories == {"ordinary_docs"} else "ordinary code change")

    def check_risk_gate(self, statuses):
        risk = statuses.get("risk-gate") or {}
        if risk.get("state") and risk.get("state") != "success":
            desc = str(risk.get("description") or "")
            if "needs owner-approved" in desc and "or agent-approved" not in desc and self.tier == TIER_GREEN:
                self.mark(TIER_RED, f"risk-gate: {desc}", "risk_gate_owner")

    def downgrade(self, coordinator, auto):
        if self.uncertain:
            return
        if (self.tier == TIER_RED and not self.red_beyond_repo
                and self.categories <= (_DOWNGRADE_REPO_CATEGORIES | {"ordinary_docs", "ordinary_code"})):
            kind = downgrade_kind(self.repo, self.pol, self.files)
            if kind:
                self.tier = TIER_YELLOW
                self.categories -= _DOWNGRADE_REPO_CATEGORIES
                self.categories.add(f"{kind}_only_downgrade")
                self.reasons.append(f"{kind}-only change; RED downgraded to YELLOW")
        if (self.tier == TIER_YELLOW and not coordinator and not self.pol.get("merge_deploys")
                and not self.funds and auto and self.categories == {"trusted_action_sha_pin"}):
            self.tier = TIER_GREEN
            self.categories.add("dependabot_patch_minor")
            self.reasons.append("Dependabot trusted-action SHA pin bump; downgraded to GREEN")

    def result(self):
        categories = sorted(self.categories)
        urgency = classify_red_urgency(self.tier, categories, reason="; ".join(self.reasons[:3]), uncertain=self.uncertain)
        return {
            "tier": self.tier, "urgency": urgency, "reasons": self.reasons, "categories": categories,
            "uncertain": self.uncertain, "unattended": self.unattended, "unattended_signals": self.signals,
        }


def classify_pr_tier(
    *,
    repo: str,
    pr: dict,
    pr_files: list[dict] | None,
    pol: dict,
    statuses: dict | None = None,
    comments: list[dict] | None = None,
    builder_login: str = "agentops-builder",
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
    overrides_path: str = "",
) -> dict:
    """Classify a PR into RED / YELLOW / GREEN from governance-native paths and diffs.

    Defaults to RED whenever classification is uncertain.
    """
    evidence = dict(builder_login=builder_login, autofix_login=autofix_login, pol=pol,
                    push_activity=push_activity, pr_commit_shas=pr_commit_shas)
    unattended, signals = detect_unattended_agent(pr, comments=comments, **evidence)

    def proof():
        return verify_supervised_push_proof(pr, owner_login=owner_login, **evidence)

    decision = _Classification(repo, pol, pr_files, unattended, signals, dependabot_kind, verify_sha_targets_fn, proof)
    decision.repository(is_coordinator_repo)
    if not isinstance(pr_files, list) or not pr_files:
        decision.mark(TIER_RED, "uncertain classification: missing PR file list", "uncertain", uncertain=True)
        return decision.result()

    decision.check_files(pr, base_contents or {}, head_contents or {}, overrides_path, allowlisted_gate_sync_ok)
    decision.final_checks(statuses or {}, is_coordinator_repo)
    return {**decision.result(), "supervision_proof": decision.proof}
