"""Same-diff carry-forward of `owner-approved` across a clean base update.

An owner approval is bound to one head. It may carry to a new head, across up to
MAX_CHAIN verified merges of the base branch, only when the
PR's own diff (`merge-base(base, head)..head`) is byte-identical for the approved
head and the new head. The id below hashes the diff bytes and rewrites only what a
base update can move without touching the PR's own change: blob ids on `index`
lines of text sections, hunk start lines and hunk function context. Every other
byte stays (whitespace, context, modes, renames, binary blob ids, a missing final
newline marker). A diff that is incomplete (truncated hunk, no trailing newline,
over the cap, or already decoded lossily) has no id and never carries.

The same algorithm runs in PrGovernance (`pr-governance/scripts/carry_forward.cjs`);
`tests/fixtures/carry-patch-id-vectors.json` is byte-identical in both repositories.
"""
from __future__ import annotations

import hashlib
import re

MAX_DIFF_BYTES = 16 * 1024 * 1024
_HUNK = re.compile(r"^@@ -\d+((?:,(\d+))?) \+\d+((?:,(\d+))?) @@")
_INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+([^\n]*)$")


def _diff_bytes(diff) -> bytes | None:
    if isinstance(diff, (bytes, bytearray)):
        return bytes(diff)
    if not isinstance(diff, str) or "\ufffd" in diff:
        return None  # a replacement character means the text was decoded lossily
    return diff.encode("utf-8")


def _normalize_section(lines: list[str]) -> list[str] | None:
    # A binary change has no hunk, so its blob ids are the only content evidence.
    binary = any(line == "GIT binary patch" or re.fullmatch(r"Binary files [^\n]* differ", line) for line in lines)
    out: list[str] = []
    left: list[int] | None = None
    for line in lines:
        if left is not None:
            mark = line[:1]
            if mark == " ":
                left[0] -= 1
                left[1] -= 1
            elif mark == "-":
                left[0] -= 1
            elif mark == "+":
                left[1] -= 1
            elif mark != "\\":
                return None
            if left[0] < 0 or left[1] < 0:
                return None
            if left == [0, 0]:
                left = None
            out.append(line)
            continue
        hunk = _HUNK.match(line)
        index = _INDEX.match(line)
        if hunk:
            left = [int(hunk.group(2)) if hunk.group(2) is not None else 1,
                    int(hunk.group(4)) if hunk.group(4) is not None else 1]
            out.append(f"@@ -{hunk.group(1)} +{hunk.group(3)} @@")
            if left == [0, 0]:
                left = None
        elif index and not binary:
            out.append(f"index ..{index.group(1)}")
        else:
            out.append(line)
    return None if left is not None else out


def normalized_patch_id(diff) -> str | None:
    """SHA-256 of the normalized diff bytes, or None when the diff is unusable."""
    raw = _diff_bytes(diff)
    if raw is None or len(raw) > MAX_DIFF_BYTES:
        return None
    text = raw.decode("latin-1")
    if not text.startswith("diff --git ") or not text.endswith("\n"):
        return None
    digest = hashlib.sha256()
    for section in re.split(r"(?m)^(?=diff --git )", text):
        if not section:
            continue
        lines = _normalize_section(section[:-1].split("\n"))
        if lines is None:
            return None
        digest.update(("\n".join(lines) + "\n").encode("latin-1"))
    return digest.hexdigest()


def carried_record(approved_sha: str, head_sha: str, patch_id: str) -> dict:
    """What the PR state comment keeps about a carried approval."""
    return {"old_head": approved_sha, "new_head": head_sha, "patch_id": patch_id, "result": "carried"}


def carried_note(record, head_sha: str) -> str:
    """Summary suffix for the current head, empty when the record is for another head."""
    if not isinstance(record, dict) or record.get("new_head") != head_sha or record.get("result") != "carried":
        return ""
    return (
        f"; owner-approved carried {str(record.get('old_head'))[:7]}->{head_sha[:7]},"
        f" patch-id {str(record.get('patch_id'))[:12]}"
    )


def on_base(gh, repo, ancestor, base):
    """Check ancestry against a pinned base SHA, including commits on the second parent."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", x or "") for x in (ancestor, base)):
        return False
    if ancestor == base:
        return True
    comparison = gh.get(f"/repos/{repo}/compare/{ancestor}...{base}")
    return isinstance(comparison, dict) and comparison.get("status") in ("ahead", "identical")


MAX_CHAIN = 5
_SHA = re.compile(r"[0-9a-f]{40}")


def _base_merge(gh, repo, sha, base_sha, coordinator):
    """Parents of a verified merge of the base branch made by GitHub or the Coordinator, else None."""
    commit = gh.get(f"/repos/{repo}/commits/{sha}")
    if not isinstance(commit, dict):
        return None
    parents = [(p or {}).get("sha") or "" for p in commit.get("parents") or []]
    verified = ((commit.get("commit") or {}).get("verification") or {}).get("verified") is True
    login = (commit.get("committer") or {}).get("login") or ""
    if len(parents) != 2 or not verified or login not in ("web-flow", f"{coordinator}[bot]"):
        return None
    return parents if on_base(gh, repo, parents[1], base_sha) else None


def merge_chain(gh, repo, sha, origin, base_sha, coordinator):
    """(heads from `sha` back to just after `origin`, newest base parent) when only such merges lie between."""
    chain, cursor, newest_base = [], sha, ""
    for _ in range(MAX_CHAIN):
        parents = _base_merge(gh, repo, cursor, base_sha, coordinator)
        if parents is None:
            return None
        newest_base = newest_base or parents[1]
        chain.append(cursor)
        cursor = parents[0]
        if cursor == origin:
            return chain, newest_base
    return None


def same_diff_update(coord, gh, repo, pr, origin, sha):
    """(patch id, chain, newest base parent) when `sha` adds only base merges to `origin` and the diff is the same."""
    base_sha = (pr.get("base") or {}).get("sha") or ""
    if origin == sha or not all(isinstance(x, str) and _SHA.fullmatch(x) for x in (origin, sha, base_sha)):
        return None
    found = merge_chain(gh, repo, sha, origin, base_sha, coord.coordinator)
    if not found:
        return None
    # Both ids are read against the current base: an approved head that can no
    # longer be fetched, or any difference in the PR's own diff, never carries.
    patch_id = coord.pr_patch_id(gh, repo, base_sha, origin)
    return (patch_id, *found) if patch_id and patch_id == coord.pr_patch_id(gh, repo, base_sha, sha) else None


def _record_fits(carry, pr, origin, chain, patch_id):
    """The Coordinator's pre-update record, if any, names this base, diff and chain."""
    if not carry:
        return True
    if not carry.get("patch_id") or carry.get("base_ref") != (pr.get("base") or {}).get("ref"):
        return False
    # Before the chain is known, only the base and the presence of an id can be judged.
    if chain is None:
        return True
    return carry.get("approved_sha") in (origin, *chain[1:]) and carry["patch_id"] == patch_id


def carried_forward(coord, gh, repo, sha, st, pr, *, last_label_ok, approved_commit_sha, commits_after, force_pushed_after):
    """Carry owner-approved across verified merges from base when the PR's own diff is byte-identical."""
    carry = st.get("owner_approved_carry", {})
    if not isinstance(carry, dict) or force_pushed_after or not last_label_ok:
        return False
    # gh pr update-branch does not stage the Coordinator's pre-update record.
    # Only the Owner event's preceding commit can anchor an unstaged update.
    origin = approved_commit_sha or carry.get("approved_sha")
    if not origin or not commits_after or commits_after[-1] != sha or not _record_fits(carry, pr, origin, None, ""):
        return False
    same = same_diff_update(coord, gh, repo, pr, origin, sha)
    if not same or not _record_fits(carry, pr, origin, same[1], same[0]):
        return False
    patch_id, chain, base_parent = same
    # The timeline also lists the commits that the merges brought in. Nothing else may follow the approval.
    if any(c not in chain and not on_base(gh, repo, c, base_parent) for c in commits_after[:-1]):
        return False
    st["owner_approval_carried"] = carried_record(origin, sha, patch_id)
    return True


def review_window_start(coord, gh, repo, pr, st, previous, sha, now):
    """Start of this head's advisory review window: a same-diff base update continues the old one."""
    kept = st.get("ai_since")
    return kept if kept and previous and same_diff_update(coord, gh, repo, pr, previous, sha) else now
