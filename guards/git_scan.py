"""Scan what a Git command, or a Git hook, is about to record or publish.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from leak_rules import scan_file, scan_text

SKIP_DIFF_PATH_RE = re.compile(
    r"(?:^|/)(?:\.gitleaks\.toml|scripts/test_(?:secret_scan|leak_guard)\.py|profiles/hooks/leak_guard\.py)$"
)


def _diff_header_rel_path(line: str) -> str | None:
    """Return normalized repo-relative path from a +++ diff header, or None."""
    if line.startswith("+++ b/"):
        return line[6:]
    if line.startswith('+++ "b/') and line.endswith('"'):
        return line[7:-1]
    if line.startswith("+++ "):
        return ""
    return None


def _scan_git_diff_output(raw: str) -> set[str]:
    hits: set[str] = set()
    skip_file = False
    for line in raw.splitlines():
        if line.startswith("diff --git "):
            skip_file = False
            continue
        header_path = _diff_header_rel_path(line)
        if header_path is not None:
            skip_file = bool(header_path and SKIP_DIFF_PATH_RE.search(header_path))
            continue
        if skip_file or not line.startswith("+"):
            continue
        hits.update(scan_text(line[1:]))
    return hits


def scan_git_diff(repo_dir: Path, *, cached: bool, paths: list[str] | None = None) -> set[str]:
    """Inspect staged or working-tree diff additions inside repo_dir."""
    args = ["git", "-C", str(repo_dir), "diff"]
    if cached:
        args.append("--cached")
    args.extend(["--no-color", "-U0"])
    if paths:
        args.append("--")
        args.extend(paths)
    proc = subprocess.run(args, capture_output=True, text=True, check=False, timeout=5)
    if proc.returncode != 0 or not proc.stdout:
        return set()
    return _scan_git_diff_output(proc.stdout)


def scan_staged(repo_dir: Path) -> set[str]:
    """Scan the staged diff for a Git hook; a Git error raises, so that the hook blocks."""
    args = ["git", "-C", str(repo_dir), "diff", "--cached", "--no-color", "-U0"]
    diff = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=60)
    return _scan_git_diff_output(diff.stdout)


def _split_push_args(args: list[str]) -> tuple[list[str], set[str]]:
    """Return positional [remote, refspec...] and boolean flags for git push."""
    value_flags = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--upload-pack"}
    flags: set[str] = set()
    positional: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            positional.extend(args[idx + 1 :])
            break
        if tok in value_flags:
            idx += 2
            continue
        if any(tok.startswith(flag + "=") for flag in (*value_flags, "--force-with-lease", "--force-if-includes", "--signed", "--recurse-submodules")):
            flags.add(tok.split("=", 1)[0])
            idx += 1
            continue
        if tok.startswith("-"):
            flags.add(tok)
            idx += 1
            continue
        positional.append(tok)
        idx += 1
    return positional, flags


def _scan_rev_range(repo_dir: Path, rev_args: list[str]) -> set[str]:
    """Scan complete commit messages and added diff lines for rev_args."""
    hits: set[str] = set()
    msg_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "log", "--format=%B", *rev_args],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if msg_proc.returncode == 0 and msg_proc.stdout:
        hits.update(scan_text(msg_proc.stdout))

    diff_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "log", "-p", "--cc", "-U0", "--no-color", "--format=", *rev_args],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if diff_proc.returncode == 0 and diff_proc.stdout:
        hits.update(_scan_git_diff_output(diff_proc.stdout))
    return hits


def _ref_exists(repo_dir: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            check=False,
            timeout=5,
        ).returncode
        == 0
    )


def _upstream_range(repo_dir: Path) -> list[str]:
    """Return the range a plain `git push` publishes."""
    upstream = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    name = upstream.stdout.strip()
    return [f"{name}..HEAD"] if upstream.returncode == 0 and name else ["HEAD", "--not", "--remotes"]


def _refspec_range(repo_dir: Path, remote: str, spec: str) -> list[str] | None:
    """Return the range one refspec publishes, or None when it deletes a branch."""
    src, colon, dst = spec.lstrip("+").partition(":")
    if colon and not src:
        return None
    dst_short = (dst if colon else src).removeprefix("refs/heads/")
    remote_ref = f"refs/remotes/{remote}/{dst_short}"
    if remote and _ref_exists(repo_dir, remote_ref):
        return [f"{remote_ref}..{src}"]
    return [src, "--not", "--remotes"]


def scan_outgoing_commits(repo_dir: Path, push_args: list[str] | None = None) -> set[str]:
    """Inspect complete outgoing commit history resolved from git push arguments."""
    positional, flags = _split_push_args(push_args or [])
    if flags & {"-d", "--delete"}:
        return set()
    if flags & {"--all", "--mirror"}:
        ranges = [["--branches", "--not", "--remotes"]]
        with_tags = bool(flags & {"--mirror", "--tags"})
    else:
        specs = [_refspec_range(repo_dir, positional[0], spec) for spec in positional[1:]]
        ranges = [spec for spec in specs if spec] if specs else [_upstream_range(repo_dir)]
        with_tags = "--tags" in flags
    if with_tags:
        ranges.append(["--tags", "--not", "--remotes"])
    return {hit for rev_args in ranges for hit in _scan_rev_range(repo_dir, rev_args)}


def scan_pushed_refs(repo_dir: Path, lines: list[str]) -> set[str]:
    """Scan the commits a pre-push hook announces on its input, whatever program pushes.

    Unlike the scan of a command line, this one knows the exact commits. A Git
    error raises, so that the hook blocks instead of passing unseen commits.
    """
    hits: set[str] = set()
    for line in lines:
        parts = line.split()
        if len(parts) != 4 or not parts[1].strip("0"):
            continue  # a deletion publishes no commits
        old = parts[3] if parts[3].strip("0") and _ref_exists(repo_dir, parts[3] + "^{commit}") else ""
        rev_args = [parts[1], "--not", "--remotes", *([old] if old else [])]
        for extra in (["--format=%B"], ["-p", "--cc", "-U0", "--no-color", "--format="]):
            log = subprocess.run(
                ["git", "-C", str(repo_dir), "log", *extra, *rev_args],
                capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=60,
            ).stdout
            hits |= scan_text(log) if len(extra) == 1 else _scan_git_diff_output(log)
    return hits


def _untracked_files(repo_dir: Path) -> list[Path]:
    status = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-files", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        check=False,
        timeout=5,
    )
    if status.returncode != 0:
        return []
    names = [item.decode("utf-8", errors="replace") for item in status.stdout.split(b"\0") if item]
    return [repo_dir / name for name in names if not SKIP_DIFF_PATH_RE.search(name)]


def _scan_add_target(repo_dir: Path, raw: str) -> set[str]:
    candidate = Path(raw).expanduser()
    path = candidate if candidate.is_absolute() else (repo_dir / candidate)
    if path.is_dir():
        return scan_git_diff(repo_dir, cached=False, paths=[raw])
    if not path.is_file() or SKIP_DIFF_PATH_RE.search(str(path)):
        return set()
    tracked = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-files", "--error-unmatch", "--", raw],
        capture_output=True,
        check=False,
        timeout=5,
    )
    if tracked.returncode == 0:
        return scan_git_diff(repo_dir, cached=False, paths=[raw])
    return scan_file(path)


def scan_add_targets(repo_dir: Path, raw_targets: list[str]) -> set[str]:
    """Scan newly added or modified targets passed to git add before commit."""
    if any(tok in ("-A", "--all", ".", "./") for tok in raw_targets):
        hits = scan_git_diff(repo_dir, cached=False)
        return hits.union(*map(scan_file, _untracked_files(repo_dir)))
    hits = set()
    return hits.union(*(_scan_add_target(repo_dir, raw) for raw in raw_targets if not raw.startswith("-")))


def _has_message(tok: str) -> bool:
    """Return True when a git commit argument carries a new message."""
    if tok.startswith(("--message=", "--file=", "-m", "-F")):
        return True
    return tok.startswith("-") and not tok.startswith("--") and ("m" in tok[1:] or "F" in tok[1:])


def _reused_revisions(commit_args: list[str]) -> list[str]:
    """Return the commits whose message this git commit takes over."""
    revs: list[str] = []
    amend = message = False
    args = iter(commit_args[: commit_args.index("--")] if "--" in commit_args else commit_args)
    for tok in args:
        if tok == "--amend":
            amend = True
        elif tok in ("-m", "--message", "-F", "--file"):
            message = True
            next(args, None)
        elif _has_message(tok):
            message = True
        elif tok in ("-C", "--reuse-message", "-c", "--reedit-message"):
            revs.extend(rev for rev in [next(args, "")] if rev)
        elif tok.startswith(("--reuse-message=", "--reedit-message=")):
            revs.append(tok.split("=", 1)[1])
        elif tok.startswith(("-C", "-c")):
            revs.append(tok[2:])
    return revs or (["HEAD"] if amend and not message else [])


def scan_reused_commit_messages(repo_dir: Path, commit_args: list[str]) -> set[str]:
    """Scan existing commit messages reused via -C/-c/--reuse-message/--amend."""
    hits: set[str] = set()
    for rev in _reused_revisions(commit_args):
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%B", rev],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            hits.update(scan_text(proc.stdout))
    return hits


def parse_git_segment(tokens: list[str], current_dir: Path) -> tuple[str | None, Path, list[str]]:
    """Return (subcommand, resolved_repo_dir, remaining_args) for a git invocation."""
    target = current_dir
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-C" and idx + 1 < len(tokens):
            candidate = Path(tokens[idx + 1]).expanduser()
            target = candidate if candidate.is_absolute() else (target / candidate)
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            candidate = Path(tok[2:]).expanduser()
            target = candidate if candidate.is_absolute() else (target / candidate)
            idx += 1
            continue
        if tok in ("-c", "--git-dir", "--work-tree", "--namespace") and idx + 1 < len(tokens):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok, (target if target.exists() else current_dir), tokens[idx + 1 :]
    return None, (target if target.exists() else current_dir), []
