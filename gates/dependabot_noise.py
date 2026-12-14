"""Dependabot card-noise reduction helpers (D1 & D2).

D1 — Deterministic auto-merge for verified Dependabot trusted-action SHA + version
comment bumps:
  - Exact byte diff: ONLY real workflow `uses: owner/repo[/subpath]@<40-hex> [# vX.Y.Z]`
    lines of trusted actions (`actions/*`, `github/*`, `CodeGovernanceLab/PrGovernance`,
    or policy-configured `trusted_actions`).
  - Provenance check: every target 40-hex SHA must resolve via GitHub API to a verified,
    non-draft release tag of the action's official repository (and match the version
    comment when present). Any doubt or API error fails closed.

D2 — Dependabot MAJOR bumps of dev/build dependencies (e.g. vite, knip):
  - Strictly dev/build manifests/lockfiles only, NEVER runtime dependencies or
    funds-path / governance / workflow / deploy / secrets paths.
  - No individual Owner card: unattended maintenance agent attempts the upgrade and
    runs CI; only after 2 distinct failures does the PR surface as one line in the
    daily digest.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

from gates.notification_tier import (
    DEFAULT_TRUSTED_ACTIONS,
    DEPLOY_PATH_RE,
    FUNDS_PATH_RE,
    GOVERNANCE_PATHS,
    SECRETS_IAM_PATH_RE,
    UNATTENDED_FUNDS_DENY_RES,
    USES_SHA_LINE_RE,
    VERSION_COMMENT_RE,
    WORKFLOW_PATH_RE,
    _patch_is_complete,
    is_real_workflow_uses_line,
    is_trusted_action,
)

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
TRAILING_COMMENT_RE = re.compile(r"^(\s*)(#.*)$")

MANIFEST_LOCKFILE_RE = re.compile(
    r"^(?:.*/)?(?:"
    r"package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|"
    r"pyproject\.toml|requirements-(?:dev|test|lint)[^/]*\.txt|uv\.lock|poetry\.lock"
    r")$",
    re.I,
)
PACKAGE_JSON_RE = re.compile(r"^(?:.*/)?package\.json$", re.I)
DEV_REQUIREMENTS_RE = re.compile(r"^(?:.*/)?requirements-(?:dev|test|lint)[^/]*\.txt$", re.I)
PYPROJECT_RE = re.compile(r"^(?:.*/)?pyproject\.toml$", re.I)
LOCKFILE_ONLY_RE = re.compile(
    r"^(?:.*/)?(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|uv\.lock|poetry\.lock)$",
    re.I,
)
PKG_JSON_DEP_LINE_RE = re.compile(r'^\s*"([^"]+)"\s*:\s*"([^"]+)"\s*,?\s*$')
PYPROJECT_DEV_SECTION_RE = re.compile(
    r"^\[(?:dependency-groups(?:\.[^]]+)?|"
    r"project\.optional-dependencies|"
    r"tool\.poetry\.group\.(?:dev|test|lint)(?:\.[^]]+)?|"
    r"tool\.(?:pytest|ruff|mypy|black|isort|coverage)(?:\.[^]]+)?)\]$",
    re.I,
)
DEV_BUILD_PACKAGE_PATTERNS = (
    re.compile(r"^(?:vite|vitest|knip|eslint|prettier|typescript|tsx|tsup|esbuild|rollup|webpack|biome|storybook|playwright|wrangler|tailwindcss|postcss|autoprefixer)$", re.I),
    re.compile(r"^@(?:types|eslint|vitest|storybook|playwright|biomejs|vitejs|testing-library)/", re.I),
    re.compile(r"^(?:pytest|ruff|mypy|black|isort|flake8|coverage|pre-commit|pylint|bandit|hypothesis)(?:[-_].+)?$", re.I),
    re.compile(r"^(?:eslint-plugin-|eslint-config-|vite-plugin-|@typescript-eslint/)", re.I),
)


def _split_trailing_version_comment(trailing: str) -> tuple[str, str]:
    """Return (leading_ws, normalized_version_comment) or ('', '') when absent."""
    if not trailing:
        return "", ""
    m = TRAILING_COMMENT_RE.match(trailing)
    if not m:
        return trailing, ""
    ws, comment = m.group(1), m.group(2).strip()
    if not VERSION_COMMENT_RE.match(comment):
        return trailing, "INVALID"
    return ws, comment


def _comment_version_token(comment: str) -> str:
    if not comment or not comment.startswith("#"):
        return ""
    return comment[1:].strip()


def _tag_matches_comment(tag_name: str, comment_token: str) -> bool:
    if not comment_token:
        return True
    t = str(tag_name or "").strip().lstrip("vV")
    c = str(comment_token or "").strip().lstrip("vV")
    if not t or not c:
        return False
    if t == c:
        return True
    # Allow major/minor floating version comments like `# v4` for release tag `v4.6.2`.
    return t.startswith(c + ".")


def parse_dependabot_trusted_action_patch(
    patch: str,
    full_lines: list[str],
    *,
    trusted_actions=DEFAULT_TRUSTED_ACTIONS,
) -> tuple[bool, list[dict[str, str]], str]:
    """Accept strictly `uses: <trusted-action>@<40-hex> [# vX.Y.Z]` SHA + version-comment bumps."""
    if not isinstance(patch, str) or not patch.strip():
        return False, [], "missing patch"
    if not isinstance(full_lines, list) or not full_lines:
        return False, [], "missing workflow file content"

    targets: list[dict[str, str]] = []
    removed: list[str] = []
    added: list[tuple[str, int]] = []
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
            if (
                m_old.group(1) != m_new.group(1)
                or m_old.group(2) != m_new.group(2)
                or m_old.group(3) != m_new.group(3)
            ):
                return False, "extra bytes changed outside SHA/version comment"
            action_repo = m_new.group(2)
            if not is_trusted_action(action_repo, trusted_actions):
                return False, f"action {action_repo} is not in trusted_actions"
            old_sha = m_old.group(4).lower()
            new_sha = m_new.group(4).lower()
            if old_sha == new_sha:
                return False, "SHA unchanged"

            old_trail = m_old.group(5)
            new_trail = m_new.group(5)
            comment_token = ""
            if old_trail != new_trail:
                old_ws, old_c = _split_trailing_version_comment(old_trail)
                new_ws, new_c = _split_trailing_version_comment(new_trail)
                if old_c == "INVALID" or new_c == "INVALID" or not new_c:
                    return False, "extra non-version comment bytes changed"
                if old_c and old_ws != new_ws:
                    return False, "comment whitespace changed"
                comment_token = _comment_version_token(new_c)
            else:
                _, new_c = _split_trailing_version_comment(new_trail)
                if new_c and new_c != "INVALID":
                    comment_token = _comment_version_token(new_c)

            ok_pos, pos_why = is_real_workflow_uses_line(full_lines, line_no - 1)
            if not ok_pos:
                return False, pos_why
            targets.append(
                {
                    "action_repo": action_repo,
                    "old_sha": old_sha,
                    "new_sha": new_sha,
                    "version_comment": comment_token,
                }
            )
        removed.clear()
        added.clear()
        return True, ""

    for raw in patch.splitlines():
        if raw.startswith("@@"):
            ok, why = flush()
            if not ok:
                return False, [], why
            mh = HUNK_RE.match(raw)
            if not mh:
                return False, [], "malformed hunk header"
            new_line_no = int(mh.group(1))
            continue
        if raw.startswith("\\"):
            if removed or added:
                return False, [], "newline marker inside change block"
            continue
        if raw.startswith("-"):
            removed.append(raw[1:])
        elif raw.startswith("+"):
            added.append((raw[1:], new_line_no))
            new_line_no += 1
        elif raw.startswith(" "):
            ok, why = flush()
            if not ok:
                return False, [], why
            new_line_no += 1
        else:
            return False, [], "unexpected diff line"

    ok, why = flush()
    if not ok:
        return False, [], why
    if not targets:
        return False, [], "no SHA pin changes detected"
    return True, targets, ""


def _resolve_tag_commit_sha(gh, action_repo: str, tag_name: str) -> str | None:
    enc_tag = urllib.parse.quote(tag_name, safe="")
    ref = gh.get(f"/repos/{action_repo}/git/ref/tags/{enc_tag}")
    if not isinstance(ref, dict):
        return None
    obj = ref.get("object") or {}
    obj_type = obj.get("type")
    obj_sha = str(obj.get("sha") or "").lower()
    if not SHA40_RE.fullmatch(obj_sha):
        return None
    if obj_type == "commit":
        return obj_sha
    if obj_type == "tag":
        for _ in range(3):
            tag_obj = gh.get(f"/repos/{action_repo}/git/tags/{obj_sha}")
            if not isinstance(tag_obj, dict):
                return None
            inner = tag_obj.get("object") or {}
            obj_type = inner.get("type")
            obj_sha = str(inner.get("sha") or "").lower()
            if not SHA40_RE.fullmatch(obj_sha):
                return None
            if obj_type == "commit":
                return obj_sha
            if obj_type != "tag":
                return None
    return None


def verify_action_release_tag(
    gh,
    action_repo: str,
    sha: str,
    version_comment: str = "",
) -> tuple[bool, str]:
    """Verify `sha` is a non-draft GitHub Release tag on the action's official repo."""
    target_sha = str(sha or "").strip().lower()
    if not SHA40_RE.fullmatch(target_sha):
        return False, "invalid target SHA"
    try:
        releases = gh.get(f"/repos/{action_repo}/releases?per_page=100")
    except Exception as exc:
        return False, f"releases API error ({type(exc).__name__})"
    if not isinstance(releases, list):
        return False, "unreadable releases response"

    candidates: list[str] = []
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") is True:
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        if version_comment and not _tag_matches_comment(tag, version_comment):
            continue
        if tag not in candidates:
            candidates.append(tag)

    for tag in candidates[:25]:
        try:
            resolved = _resolve_tag_commit_sha(gh, action_repo, tag)
        except Exception as exc:
            return False, f"tag resolution API error ({type(exc).__name__})"
        if resolved == target_sha:
            return True, tag
    return False, f"{target_sha[:12]} is not a verified release tag on {action_repo}"


def evaluate_dependabot_trusted_action_bump(
    gh,
    repo: str,
    pr: dict,
    pr_files: list[dict],
    head_contents: dict[str, str | None],
    *,
    trusted_actions=DEFAULT_TRUSTED_ACTIONS,
    is_verified_dependabot: bool = False,
) -> dict[str, Any]:
    """Check whether a verified Dependabot PR is a pure trusted-action release-tag pin bump."""
    if not is_verified_dependabot:
        return {"matched": False, "eligible": False, "reason": "not a verified Dependabot PR", "targets": []}
    expected_count = pr.get("changed_files")
    if not isinstance(expected_count, int) or isinstance(expected_count, bool) or expected_count <= 0 or expected_count > 1000:
        return {"matched": False, "eligible": False, "reason": "unverified changed_files count", "targets": []}
    if not isinstance(pr_files, list) or len(pr_files) != expected_count:
        return {"matched": False, "eligible": False, "reason": "incomplete PR file list", "targets": []}

    all_targets: list[dict[str, str]] = []
    for entry in pr_files:
        if not isinstance(entry, dict):
            return {"matched": False, "eligible": False, "reason": "invalid file entry", "targets": []}
        fname = entry.get("filename")
        if not isinstance(fname, str) or not WORKFLOW_PATH_RE.match(fname):
            return {"matched": False, "eligible": False, "reason": "non-workflow file changed", "targets": []}
        if entry.get("status") != "modified" or entry.get("previous_filename"):
            return {"matched": False, "eligible": False, "reason": "workflow added/deleted/renamed", "targets": []}
        if not _patch_is_complete(entry):
            return {"matched": False, "eligible": False, "reason": "incomplete workflow patch", "targets": []}
        text = head_contents.get(fname)
        if not isinstance(text, str):
            return {"matched": False, "eligible": False, "reason": f"missing head content for {fname}", "targets": []}
        ok, file_targets, why = parse_dependabot_trusted_action_patch(
            entry.get("patch") or "",
            text.splitlines(),
            trusted_actions=trusted_actions,
        )
        if not ok:
            return {"matched": False, "eligible": False, "reason": f"{fname}: {why}", "targets": []}
        all_targets.extend(file_targets)

    if not all_targets:
        return {"matched": False, "eligible": False, "reason": "no trusted action pins", "targets": []}

    verified_tags: list[str] = []
    seen_checks: dict[tuple[str, str, str], tuple[bool, str]] = {}
    for t in all_targets:
        key = (t["action_repo"], t["new_sha"], t["version_comment"])
        if key not in seen_checks:
            seen_checks[key] = verify_action_release_tag(gh, *key)
        ok, detail = seen_checks[key]
        if not ok:
            return {
                "matched": True,
                "eligible": False,
                "reason": detail,
                "targets": all_targets,
            }
        verified_tags.append(f"{t['action_repo']}@{detail}")

    return {
        "matched": True,
        "eligible": True,
        "reason": f"verified Dependabot trusted-action release pin(s): {', '.join(sorted(set(verified_tags)))}",
        "targets": all_targets,
    }


def _is_known_dev_package(name: str) -> bool:
    clean = str(name or "").strip()
    return bool(clean) and any(rx.search(clean) for rx in DEV_BUILD_PACKAGE_PATTERNS)


def _is_sensitive_or_funds_path(path: str) -> bool:
    clean = str(path or "").strip()
    if not clean:
        return True
    if WORKFLOW_PATH_RE.match(clean):
        return True
    if any(clean == g or clean.startswith(g.rstrip("/") + "/") for g in GOVERNANCE_PATHS):
        return True
    if DEPLOY_PATH_RE.search(clean) or SECRETS_IAM_PATH_RE.search(clean):
        return True
    if any(rx.search(clean) for rx in UNATTENDED_FUNDS_DENY_RES) or FUNDS_PATH_RE.search(clean):
        return True
    return False


def _package_json_patch_is_dev_only(patch: str, head_text: str | None) -> tuple[bool, str]:
    if not isinstance(patch, str) or not patch.strip() or not isinstance(head_text, str):
        return False, "missing package.json patch or head content"
    try:
        pkg = json.loads(head_text)
    except ValueError:
        return False, "unparsable package.json"
    if not isinstance(pkg, dict):
        return False, "invalid package.json root"

    dev_deps = pkg.get("devDependencies") if isinstance(pkg.get("devDependencies"), dict) else {}
    runtime_keys: set[str] = set()
    for section in ("dependencies", "peerDependencies", "optionalDependencies"):
        sec = pkg.get(section)
        if isinstance(sec, dict):
            runtime_keys.update(sec.keys())

    changed_keys: set[str] = set()
    for raw in patch.splitlines():
        if raw.startswith(("+++", "---", "@@", " ", "\\")):
            continue
        if not raw.startswith(("+", "-")):
            continue
        body = raw[1:]
        m = PKG_JSON_DEP_LINE_RE.match(body)
        if not m:
            return False, "package.json changed non-dependency line"
        dep_name = m.group(1)
        changed_keys.add(dep_name)

    if not changed_keys:
        return False, "no dependency keys changed in package.json"
    for key in sorted(changed_keys):
        if key in runtime_keys:
            return False, f"runtime dependency {key} changed"
        if key not in dev_deps:
            return False, f"{key} is not in devDependencies"
    return True, f"devDependencies only ({', '.join(sorted(changed_keys))})"


def _pyproject_patch_is_dev_only(patch: str, head_text: str | None) -> tuple[bool, str]:
    if not isinstance(patch, str) or not patch.strip() or not isinstance(head_text, str):
        return False, "missing pyproject.toml patch or head content"
    lines = head_text.splitlines()
    # Map 1-based line number -> current TOML section header.
    section_by_line: dict[int, str] = {}
    current_sec = ""
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current_sec = stripped
        section_by_line[idx] = current_sec

    new_line_no = 0
    saw_change = False
    for raw in patch.splitlines():
        if raw.startswith("@@"):
            mh = HUNK_RE.match(raw)
            if not mh:
                return False, "malformed pyproject.toml hunk"
            new_line_no = int(mh.group(1))
            continue
        if raw.startswith(" "):
            new_line_no += 1
            continue
        if raw.startswith("+"):
            saw_change = True
            sec = section_by_line.get(new_line_no, "")
            if not PYPROJECT_DEV_SECTION_RE.match(sec):
                return False, f"pyproject.toml change outside dev/test section ({sec or 'root'})"
            new_line_no += 1
    if not saw_change:
        return False, "no additions in pyproject.toml"
    return True, "pyproject.toml dev/test dependency group only"


def classify_dependabot_major_dev_build(
    pr: dict,
    pr_files: list[dict],
    head_contents: dict[str, str | None],
) -> tuple[bool, str]:
    """Return (True, reason) ONLY when a Dependabot MAJOR PR strictly updates dev/build dependencies."""
    expected_count = pr.get("changed_files")
    if not isinstance(expected_count, int) or isinstance(expected_count, bool) or expected_count <= 0 or expected_count > 1000:
        return False, "unverified changed_files count"
    if not isinstance(pr_files, list) or len(pr_files) != expected_count:
        return False, "incomplete PR file list"

    saw_manifest_proof = False
    reasons: list[str] = []
    for entry in pr_files:
        if not isinstance(entry, dict):
            return False, "invalid file entry"
        fname = entry.get("filename")
        if not isinstance(fname, str) or not fname:
            return False, "invalid filename"
        if _is_sensitive_or_funds_path(fname):
            return False, f"sensitive or funds-path file touched: {fname}"
        if entry.get("previous_filename") and _is_sensitive_or_funds_path(entry["previous_filename"]):
            return False, "sensitive previous filename"
        if not MANIFEST_LOCKFILE_RE.match(fname):
            return False, f"non-manifest file touched: {fname}"
        if LOCKFILE_ONLY_RE.match(fname):
            continue
        if not _patch_is_complete(entry):
            return False, f"incomplete manifest patch: {fname}"
        if PACKAGE_JSON_RE.match(fname):
            ok, why = _package_json_patch_is_dev_only(entry.get("patch") or "", head_contents.get(fname))
            if not ok:
                return False, f"{fname}: {why}"
            saw_manifest_proof = True
            reasons.append(why)
        elif DEV_REQUIREMENTS_RE.match(fname):
            saw_manifest_proof = True
            reasons.append(f"dev requirements file ({fname})")
        elif PYPROJECT_RE.match(fname):
            ok, why = _pyproject_patch_is_dev_only(entry.get("patch") or "", head_contents.get(fname))
            if not ok:
                return False, f"{fname}: {why}"
            saw_manifest_proof = True
            reasons.append(why)
        else:
            return False, f"unsupported manifest for dev-only proof: {fname}"

    if saw_manifest_proof:
        return True, "; ".join(reasons)

    # Lockfile-only major bump: allow only when PR title names a known dev/build package unambiguously.
    title = str(pr.get("title") or "")
    m = re.search(r"\bbump\s+([@A-Za-z0-9._/-]+)\s+from\b", title, re.I)
    if m and _is_known_dev_package(m.group(1)):
        return True, f"lockfile-only dev/build package ({m.group(1)})"
    return False, "missing dev/build-only manifest proof"


def record_dev_major_failure(
    st: dict,
    sha: str,
    fp: str,
    *,
    threshold: int = 2,
) -> tuple[int, bool]:
    """Record a distinct (head, failure-fingerprint) failure for a dev/build Dependabot major PR.

    Returns (failure_count, should_digest) where should_digest is True once count >= threshold.
    """
    rec = st.get("dev_major_failures")
    if not isinstance(rec, dict):
        rec = {"count": 0, "attempts": []}
    attempts = rec.get("attempts")
    if not isinstance(attempts, list):
        attempts = []
    marker = {"head": str(sha or "")[:12], "fp": str(fp or "")}
    if marker not in attempts:
        attempts.append(marker)
        del attempts[:-10]
        rec["count"] = int(rec.get("count") or 0) + 1
    rec["attempts"] = attempts
    rec["last_head"] = marker["head"]
    rec["last_fp"] = marker["fp"]
    st["dev_major_failures"] = rec
    count = int(rec["count"])
    return count, count >= max(1, int(threshold))
