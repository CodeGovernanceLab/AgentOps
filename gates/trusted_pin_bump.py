"""Deterministic verification for pure CodeGovernanceLab/PrGovernance pin-bump PRs.

A PR qualifies for deterministic GREEN auto-merge (no AI review, no Owner card) ONLY when:
  1. Every changed file is either a workflow YAML (`.github/workflows/*.yml|yaml`) or a
     governance config file (`.github/governance/*` or `governance/*`), modified in place
     with complete patches and an exact positive `changed_files` count <= 1000.
  2. Every changed byte in workflow files is strictly a 40-hex SHA replacement on a real
     `uses: CodeGovernanceLab/PrGovernance[/...]@<40-hex>` line (no comment or extra byte edits).
  3. Every changed byte in governance config files is strictly a 40-hex SHA replacement on
     a pinned-SHA line (e.g. `prgovernance_sha`, `pin_sha`, `policy_pin_sha`, `policy-revision`).
  4. Every new target SHA is proven via GitHub API to be on `CodeGovernanceLab/PrGovernance`
     `main` AND either merged via an Owner-approved PR (`owner-approved` applied by Owner) or
     pointed to by an Owner-authored non-draft release tag.

Any extra byte -> normal tiering. Any provenance doubt or API failure -> RED (fail closed).
"""
from __future__ import annotations

import re
import urllib.parse
from typing import Any

from gates.notification_tier import (
    USES_SHA_LINE_RE,
    WORKFLOW_PATH_RE,
    _patch_is_complete,
    is_real_workflow_uses_line,
)

PRG_REPO = "CodeGovernanceLab/PrGovernance"
PRG_REPO_LOWER = PRG_REPO.lower()
SHA40_RE = re.compile(r"\b[0-9a-f]{40}\b")

GOV_CONFIG_PIN_PATH_RE = re.compile(
    r"^(?:\.github/governance|governance)/(?:policy|autoland|pins|pin|prgovernance|governance)[A-Za-z0-9._-]*\.(?:json|ya?ml|toml|txt)$|"
    r"^(?:\.github/governance|governance)/policy-revision$",
    re.I,
)
GOV_PIN_LINE_RE = re.compile(
    r"^(?:"
    r"\s*['\"]?(?:[A-Za-z0-9_.-]*(?:pin|prg|prgovernance|governance|policy)[A-Za-z0-9_.-]*_?sha|policy[-_]?revision|prgovernance[-_]?ref)['\"]?\s*[:=]\s*['\"]?([0-9a-f]{40})['\"]?\s*,?\s*$|"
    r"\s*([0-9a-f]{40})\s*$"
    r")",
    re.I,
)


def _extract_gov_pin_sha(line: str, is_bare_revision_file: bool) -> tuple[str | None, str]:
    m = GOV_PIN_LINE_RE.match(line)
    if not m:
        return None, ""
    if m.group(2) is not None and not is_bare_revision_file:
        return None, ""
    sha = (m.group(1) or m.group(2) or "").lower()
    if len(sha) != 40:
        return None, ""
    # Replace only the matched 40-hex SHA so every surrounding byte must match identically.
    start, end = m.span(1 if m.group(1) is not None else 2)
    skeleton = line[:start] + "<SHA>" + line[end:]
    return sha, skeleton


def parse_pure_prg_workflow_patch(
    patch: str,
    full_lines: list[str],
) -> tuple[bool, list[str], str]:
    """Accept strictly byte-identical `uses: CodeGovernanceLab/PrGovernance[/...]@<40-hex>` SHA bumps."""
    if not isinstance(patch, str) or not patch.strip():
        return False, [], "missing patch"
    if not isinstance(full_lines, list) or not full_lines:
        return False, [], "missing full workflow file lines"
    shas: list[str] = []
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
            if m_old.group(2).lower() != PRG_REPO_LOWER or m_new.group(2).lower() != PRG_REPO_LOWER:
                return False, f"action repo is not {PRG_REPO}"
            # Require EVERY surrounding byte (indent, repo, subpath, trailing spaces/comment) identical.
            if (
                m_old.group(1) != m_new.group(1)
                or m_old.group(2) != m_new.group(2)
                or m_old.group(3) != m_new.group(3)
                or m_old.group(5) != m_new.group(5)
            ):
                return False, "extra byte changed outside SHA"
            if m_old.group(4) == m_new.group(4):
                return False, "SHA unchanged"
            ok_pos, pos_why = is_real_workflow_uses_line(full_lines, line_no - 1)
            if not ok_pos:
                return False, pos_why
            shas.append(m_new.group(4).lower())
        removed.clear()
        added.clear()
        return True, ""

    for raw in patch.splitlines():
        if raw.startswith("@@"):
            ok, why = flush()
            if not ok:
                return False, [], why
            mh = hunk_re.match(raw)
            if not mh:
                return False, [], "malformed hunk header"
            new_line_no = int(mh.group(1))
            continue
        if raw.startswith("\\"):
            if removed or added:
                return False, [], "newline marker inside change block"
            continue
        if raw.startswith("-"):
            if added:
                ok, why = flush()
                if not ok:
                    return False, [], why
            removed.append(raw[1:])
        elif raw.startswith("+"):
            added.append((raw[1:], new_line_no))
            new_line_no += 1
        else:
            ok, why = flush()
            if not ok:
                return False, [], why
            new_line_no += 1
    ok, why = flush()
    if not ok:
        return False, [], why
    if not shas:
        return False, [], "no PrGovernance SHA replacements found"
    return True, shas, "ok"


def parse_pure_gov_config_sha_patch(
    path: str,
    patch: str,
) -> tuple[bool, list[str], str]:
    """Accept strictly byte-identical 40-hex SHA line replacements in governance pin config."""
    if not GOV_CONFIG_PIN_PATH_RE.match(path or ""):
        return False, [], f"not an eligible governance pin config: {path}"
    if not isinstance(patch, str) or not patch.strip():
        return False, [], "missing patch"
    is_bare = path.endswith("/policy-revision")
    shas: list[str] = []
    removed: list[str] = []
    added: list[str] = []

    def flush() -> tuple[bool, str]:
        if not removed and not added:
            return True, ""
        if len(removed) != len(added):
            return False, "asymmetric diff lines"
        for old_line, new_line in zip(removed, added):
            old_sha, old_skel = _extract_gov_pin_sha(old_line, is_bare)
            new_sha, new_skel = _extract_gov_pin_sha(new_line, is_bare)
            if not old_sha or not new_sha:
                return False, "non-pin line modified in governance config"
            if old_skel != new_skel:
                return False, "extra byte changed outside pinned SHA"
            if old_sha == new_sha:
                return False, "SHA unchanged"
            shas.append(new_sha)
        removed.clear()
        added.clear()
        return True, ""

    for raw in patch.splitlines():
        if raw.startswith("@@"):
            ok, why = flush()
            if not ok:
                return False, [], why
            continue
        if raw.startswith("\\"):
            if removed or added:
                return False, [], "newline marker inside change block"
            continue
        if raw.startswith("-"):
            if added:
                ok, why = flush()
                if not ok:
                    return False, [], why
            removed.append(raw[1:])
        elif raw.startswith("+"):
            added.append(raw[1:])
        else:
            ok, why = flush()
            if not ok:
                return False, [], why
    ok, why = flush()
    if not ok:
        return False, [], why
    if not shas:
        return False, [], "no governance config SHA replacements found"
    return True, shas, "ok"


def analyze_pure_prg_pin_bump(
    *,
    pr: dict,
    pr_files: list[dict] | None,
    head_contents: dict[str, str | None],
) -> tuple[bool, list[str], str]:
    """Return (is_pure_prg_pin_bump, distinct_target_shas, reason)."""
    if not isinstance(pr_files, list) or not pr_files:
        return False, [], "missing PR file list"
    expected_count = pr.get("changed_files")
    if (
        isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count <= 0
        or expected_count > 1000
        or len(pr_files) != expected_count
    ):
        return False, [], "PR file list completeness unconfirmed"

    shas: list[str] = []
    for f in pr_files:
        if not isinstance(f, dict):
            return False, [], "invalid file entry"
        fname = f.get("filename")
        if not isinstance(fname, str) or not fname:
            return False, [], "missing filename"
        if f.get("status") != "modified" or f.get("previous_filename"):
            return False, [], f"file not modified in place: {fname}"
        if not _patch_is_complete(f):
            return False, [], f"incomplete patch: {fname}"
        patch = str(f.get("patch") or "")
        if WORKFLOW_PATH_RE.match(fname):
            head_text = head_contents.get(fname)
            if not isinstance(head_text, str):
                return False, [], f"unable to read workflow {fname} at head"
            ok, wf_shas, why = parse_pure_prg_workflow_patch(patch, head_text.splitlines())
            if not ok:
                return False, [], f"{fname}: {why}"
            shas.extend(wf_shas)
        elif GOV_CONFIG_PIN_PATH_RE.match(fname):
            ok, cfg_shas, why = parse_pure_gov_config_sha_patch(fname, patch)
            if not ok:
                return False, [], f"{fname}: {why}"
            shas.extend(cfg_shas)
        else:
            return False, [], f"non-pin file modified: {fname}"

    distinct = list(dict.fromkeys(shas))
    if not distinct:
        return False, [], "no PrGovernance SHAs changed"
    return True, distinct, "ok"


def _pr_has_verified_owner_approval(
    client: Any,
    prg_repo: str,
    pr_obj: dict,
    owner_login: str,
) -> bool:
    if not owner_login:
        return False
    labels = {
        str(lb.get("name") if isinstance(lb, dict) else lb)
        for lb in (pr_obj.get("labels") or [])
    }
    if "owner-approved" not in labels:
        return False
    pr_num = pr_obj.get("number")
    if not isinstance(pr_num, int):
        return False
    # Verify via timeline that the configured human Owner actually applied `owner-approved`
    # and did not subsequently remove it.
    try:
        timeline = client.pages(f"/repos/{prg_repo}/issues/{pr_num}/timeline") or []
    except Exception:
        return False
    approved = False
    owner_low = owner_login.strip().lower()
    for ev in timeline:
        if not isinstance(ev, dict):
            continue
        etype = ev.get("event")
        if etype not in ("labeled", "unlabeled"):
            continue
        if (ev.get("label") or {}).get("name") != "owner-approved":
            continue
        actor = ev.get("actor") or {}
        if etype == "labeled":
            approved = (
                actor.get("type") != "Bot"
                and str(actor.get("login") or "").strip().lower() == owner_low
            )
        else:
            approved = False
    return approved


def _sha_has_owner_approved_release_tag(
    client: Any,
    prg_repo: str,
    sha: str,
    owner_login: str,
) -> bool:
    if not owner_login:
        return False
    try:
        tags = client.pages(f"/repos/{prg_repo}/tags?per_page=100") or []
    except Exception:
        return False
    matching_tags = [
        str(t.get("name") or "")
        for t in tags
        if isinstance(t, dict) and ((t.get("commit") or {}).get("sha") or "").lower() == sha
    ]
    if not matching_tags:
        return False
    owner_low = owner_login.strip().lower()
    for tag_name in matching_tags:
        if not tag_name:
            continue
        try:
            rel = client.get(f"/repos/{prg_repo}/releases/tags/{urllib.parse.quote(tag_name, safe='')}")
        except Exception:
            rel = None
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        author = rel.get("author") or {}
        if author.get("type") != "Bot" and str(author.get("login") or "").strip().lower() == owner_low:
            return True
    return False


def verify_prgovernance_sha_provenance(
    client: Any,
    shas: list[str],
    *,
    owner_login: str,
    prg_repo: str = PRG_REPO,
) -> tuple[bool, str]:
    """Prove every SHA is on PrGovernance main AND merged with owner-approved (or Owner release tag)."""
    if not shas:
        return False, "no target SHAs to verify"
    if not owner_login or not owner_login.strip():
        return False, "owner login unconfigured; cannot verify PrGovernance SHA provenance"
    try:
        meta = client.get(f"/repos/{prg_repo}")
    except Exception:
        return False, f"failed to read {prg_repo} repository metadata"
    default_branch = str((meta or {}).get("default_branch") or "").strip()
    if default_branch != "main":
        return False, f"unexpected {prg_repo} default branch: {default_branch or 'missing'}"

    for raw_sha in dict.fromkeys(shas):
        sha = str(raw_sha or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return False, f"invalid SHA format: {raw_sha}"
        try:
            cmp_data = client.get(f"/repos/{prg_repo}/compare/{sha}...main")
        except Exception:
            return False, f"failed to compare {sha[:8]} against {prg_repo} main"
        if not isinstance(cmp_data, dict) or cmp_data.get("status") not in ("ahead", "identical"):
            return False, f"{sha[:8]} is not on {prg_repo} main"

        # Path A: merged PR on main with verified owner-approved label from Owner.
        approved = False
        try:
            pulls = client.get(f"/repos/{prg_repo}/commits/{sha}/pulls") or []
        except Exception:
            pulls = None
        if isinstance(pulls, list):
            for pr_obj in pulls:
                if not isinstance(pr_obj, dict):
                    continue
                if not pr_obj.get("merged_at"):
                    continue
                if ((pr_obj.get("base") or {}).get("ref") or "") != "main":
                    continue
                if _pr_has_verified_owner_approval(client, prg_repo, pr_obj, owner_login):
                    approved = True
                    break

        # Path B: Owner-authored non-draft release tag pointing directly to sha.
        if not approved:
            approved = _sha_has_owner_approved_release_tag(client, prg_repo, sha, owner_login)

        if not approved:
            return False, f"{sha[:8]} on {prg_repo} main lacks verified owner-approved PR or release tag provenance"

    return True, f"verified {len(set(shas))} owner-approved {prg_repo} main SHA(s)"
