#!/usr/bin/env python3
"""Enforce splitting code logic changes from large data/generated file diffs.

Mixing code edits with large bulk data diffs (for example 500+ changed lines in
a JSON/CSV catalog) causes AI code reviewers to truncate diffs (``coverage:
partial``) and stalls Autoland. This check fails closed when a pull request
contains both code files and large data files unless explicitly exempted.

Usage:
  agentops-pr-scope --base <sha> --head <sha> [--max-data-lines 500] [--allow-mixed]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

CODE_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs",
    ".java", ".kt", ".swift", ".dart", ".c", ".cc", ".cpp", ".h", ".hpp",
    ".sh", ".bash", ".zsh", ".rb", ".php", ".yml", ".yaml",
}
DATA_EXTENSIONS = {".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".sql", ".xml"}


def parse_numstat_z(raw: bytes) -> list[tuple[int | None, int | None, str]]:
    """Parse ``git diff --numstat -z`` output into (added, deleted, path) tuples."""
    if not raw:
        return []
    tokens = raw.split(b"\0")
    entries: list[tuple[int | None, int | None, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        parts = tok.split(b"\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        add_b, del_b, path_b = parts
        added = None if add_b == b"-" else int(add_b)
        deleted = None if del_b == b"-" else int(del_b)
        if path_b == b"":
            # Rename entry in -z mode: empty path token followed by old_path\0new_path\0
            if i + 2 < len(tokens):
                path = tokens[i + 2].decode("utf-8", errors="replace")
                i += 3
            else:
                break
        else:
            path = path_b.decode("utf-8", errors="replace")
            i += 1
        entries.append((added, deleted, path))
    return entries


def classify_path(path: str) -> str:
    p = Path(path)
    ext = p.suffix.lower()
    if ext in DATA_EXTENSIONS:
        return "data"
    if ext in CODE_EXTENSIONS:
        return "code"
    if not ext and p.parts and p.parts[0] == "bin":
        return "code"
    return "other"


def evaluate_scope(
    entries: list[tuple[int | None, int | None, str]],
    *,
    max_data_lines: int = 500,
) -> tuple[bool, list[str], list[tuple[str, int]]]:
    """Return (ok, code_files, large_data_files)."""
    code_files: list[str] = []
    large_data: list[tuple[str, int]] = []
    for added, deleted, path in entries:
        kind = classify_path(path)
        if kind == "code":
            code_files.append(path)
        elif kind == "data":
            total = (added or 0) + (deleted or 0)
            if total >= max_data_lines or (added is None and deleted is None):
                large_data.append((path, total))
    ok = not (code_files and large_data)
    return ok, code_files, large_data


def read_git_numstat(base: str, head: str, repo_dir: str = ".") -> list[tuple[int | None, int | None, str]]:
    res = subprocess.run(
        ["git", "-C", repo_dir, "diff", "--numstat", "-z", f"{base}...{head}"],
        capture_output=True,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed ({res.returncode}): {err}")
    return parse_numstat_z(res.stdout)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Reject PRs mixing code edits with large data diffs.")
    parser.add_argument("--base", required=True, help="Base commit SHA or ref")
    parser.add_argument("--head", required=True, help="Head commit SHA or ref")
    parser.add_argument("--repo-dir", default=".", help="Git working tree path")
    parser.add_argument(
        "--max-data-lines",
        type=int,
        default=int(os.environ.get("AGENTOPS_MAX_DATA_LINES") or 500),
        help="Changed-line threshold for large data files (default: 500)",
    )
    parser.add_argument(
        "--allow-mixed",
        action="store_true",
        help="Allow mixed code + large data diffs (also enabled via ALLOW_MIXED_DIFF=1)",
    )
    args = parser.parse_args(argv)
    if args.max_data_lines < 1:
        parser.error("--max-data-lines must be positive")
    entries = read_git_numstat(args.base, args.head, args.repo_dir)
    ok, code_files, large_data = evaluate_scope(entries, max_data_lines=args.max_data_lines)
    if ok:
        print(f"pr-scope ok: {len(code_files)} code file(s), {len(large_data)} large data file(s)")
        return 0
    allow = args.allow_mixed or os.environ.get("ALLOW_MIXED_DIFF", "").strip() in ("1", "true", "yes")
    data_desc = ", ".join(f"{p} ({n} lines)" for p, n in large_data)
    code_desc = ", ".join(code_files[:8]) + (" ..." if len(code_files) > 8 else "")
    if allow:
        print(f"pr-scope waived (allow-mixed-diff): code=[{code_desc}] large_data=[{data_desc}]")
        return 0
    print(
        "pr-scope FAILED: pull request mixes code changes with large data file updates "
        f"(>= {args.max_data_lines} changed lines).\n"
        f"  Code files ({len(code_files)}): {code_desc}\n"
        f"  Large data files ({len(large_data)}): {data_desc}\n"
        "Split code logic changes and bulk data updates into separate PRs so AI review "
        "keeps complete coverage, or apply the `allow-mixed-diff` label if genuinely coupled.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
