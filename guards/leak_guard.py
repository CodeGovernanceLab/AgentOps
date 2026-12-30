#!/usr/bin/env python3
"""Leak guard for coding tools and Git. The scan does not depend on a model or vendor.

`--host NAME` runs it as a tool hook: it blocks outbound git commits, git pushes,
GitHub mutations (pr, issue, release, gist, api), HTTP uploads with curl, and MCP
tools that write to a service, when the command text, staged diff, or payload
file matches disallowed personal info or real cloud IDs.

`--git pre-commit|commit-msg|pre-push` runs it as a Git hook with the arguments
and input Git gives, for every tool that has no hooks of its own.

Never prints matched values. File edits are not scanned: they are checked when
they are committed or sent.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path

from git_scan import (
    parse_git_segment,
    scan_add_targets,
    scan_git_diff,
    scan_outgoing_commits,
    scan_pushed_refs,
    scan_reused_commit_messages,
    scan_staged,
)
from guard_tools import (
    MCP_GITHUB_RE,
    extract_flag_files,
    extract_tool_context,
    mcp_write_texts,
    published_files,
    upload_payloads,
)
from hook_reply import run_hook
from leak_rules import scan_file, scan_text
from shell_text import split_shell_segments

GIT_HOOKS = ("pre-commit", "commit-msg", "pre-push")
# `git commit -v` shows the diff below this line and removes it from the message.
SCISSORS = "# ------------------------ >8 ------------------------"

MUTATION_RE = re.compile(
    r"(?:^|[;&|\n]\s*|(?:&&|\|\|)\s*)(?:"
    r"git\s+(?:-[Cc]\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s+)*(?:commit|push)\b"
    r"|gh\s+(?:pr|issue|release|gist)\s+(?:create|edit|comment|review)\b"
    r")",
    re.MULTILINE,
)
HTTP_UPLOAD_RE = re.compile(r"(?:^|[;&|\n(]\s*)(?:gh\s+api\b|curl\s)", re.MULTILINE)


def extract_command_and_cwd(payload: dict, host: str) -> tuple[str, str]:
    """Extract the shell command and working directory from a hook payload.

    Antigravity nests the command under toolCall.args. Claude, Codex, and
    Gemini use tool_input. Cursor's beforeShellExecution puts command at the
    top level. A nested command wins when both are present.
    """
    cwd = payload.get("cwd") or "."
    if host == "antigravity":
        tool_call = payload.get("toolCall") or {}
        args = tool_call.get("args") or {}
        command = args.get("CommandLine") or args.get("command") or ""
        return str(command), str(cwd)
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if isinstance(tool_input, dict):
        command = tool_input.get("command") or tool_input.get("CommandLine") or ""
        if command:
            return str(command), str(cwd)
    command = payload.get("command") or ""
    return (command if isinstance(command, str) else ""), str(cwd)


def _verdict(rule_ids: set[str], sources: list[str]) -> tuple[bool, str]:
    if not rule_ids:
        return True, ""
    return False, (
        f"Blocked outbound mutation by leak-guard ({' and '.join(sources)}): "
        f"matched {', '.join(sorted(rule_ids))}. Replace real IDs, buckets, IPs, or personal data "
        f"with placeholders or env/vars references before committing or posting."
    )


def evaluate_mcp(tool_name: str, args: object) -> tuple[bool, str]:
    """Check what an MCP tool writes to a service.

    The personal rule applies to GitHub only: the user may write about their own
    taxes in a private mail or document. Cloud identifiers are checked everywhere.
    """
    hits = {rule for text in mcp_write_texts(tool_name, args) for rule in scan_text(text)}
    if not MCP_GITHUB_RE.search(tool_name):
        hits.discard("personal-tax-or-capital")
    return _verdict(hits, ["tool arguments"])


def _commit_includes_unstaged(args: list[str]) -> bool:
    for tok in args:
        if tok == "--all":
            return True
        if tok.startswith("-") and not tok.startswith("--") and "a" in tok[1:]:
            return True
    return False


def _scan_commit(repo_dir: Path, rest: list[str], pending: list[str] | None) -> list[tuple[str, set[str]]]:
    """Scan everything one `git commit` would record."""
    found = [("staged diff", scan_git_diff(repo_dir, cached=True))]
    if pending is not None:
        found.append(("pending staged diff", scan_add_targets(repo_dir, pending)))
    if _commit_includes_unstaged(rest):
        found.append(("pending staged diff", scan_git_diff(repo_dir, cached=False)))
    for msg_path in extract_flag_files(rest, repo_dir, long_flags=("--file",), short_flags=("-F",)):
        found.append(("message file", scan_file(msg_path)))
    found.append(("reused commit message", scan_reused_commit_messages(repo_dir, rest)))
    return found


def _scan_segment(
    tokens: list[str], current_dir: Path, pending_adds: dict[Path, list[str]]
) -> list[tuple[str, set[str]]]:
    """Scan one shell segment; `git add` targets are remembered for a later commit."""
    if tokens[0] == "git":
        subcmd, repo_dir, rest = parse_git_segment(tokens, current_dir)
        resolved_repo = repo_dir.resolve()
        if subcmd == "add":
            pending_adds.setdefault(resolved_repo, []).extend(rest)
        elif subcmd == "commit":
            return _scan_commit(repo_dir, rest, pending_adds.get(resolved_repo))
        elif subcmd == "push":
            return [("outgoing commits", scan_outgoing_commits(repo_dir, rest))]
        return []
    if tokens[0] == "curl" or tokens[:2] == ["gh", "api"]:
        texts, files = upload_payloads(tokens, current_dir)
        scans = [*map(scan_text, texts), *map(scan_file, files)]
        return [("uploaded data", set().union(*scans))]
    return [("body file", scan_file(path)) for path in published_files(tokens, current_dir)]


def _changed_dir(tokens: list[str], current_dir: Path) -> Path | None:
    """Return the directory after a `cd` segment, or None for any other segment."""
    if tokens[0] != "cd" or len(tokens) < 2 or tokens[1].startswith("-"):
        return None
    candidate = Path(tokens[1]).expanduser()
    next_dir = candidate if candidate.is_absolute() else (current_dir / candidate)
    return next_dir if next_dir.exists() else current_dir


def _scan_command(command: str, current_dir: Path) -> list[tuple[str, set[str]]]:
    """Scan every segment of a shell command, following `cd` and `git add`."""
    found: list[tuple[str, set[str]]] = []
    pending_adds: dict[Path, list[str]] = {}
    for segment in split_shell_segments(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        if not tokens:
            continue
        next_dir = _changed_dir(tokens, current_dir)
        if next_dir is not None:
            current_dir = next_dir
            continue
        found.extend(_scan_segment(tokens, current_dir, pending_adds))
    return found


def evaluate(payload: dict, host: str) -> tuple[bool, str]:
    """Evaluate a PreToolUse payload and return (allowed, reason)."""
    tool_name, args, _ = extract_tool_context(payload, host)
    if tool_name.startswith("mcp_"):
        return evaluate_mcp(tool_name, args)

    command, cwd = extract_command_and_cwd(payload, host)
    is_mutation = bool(MUTATION_RE.search(command))
    if not is_mutation and not HTTP_UPLOAD_RE.search(command):
        return True, ""

    found: list[tuple[str, set[str]]] = [("command args", scan_text(command))] if is_mutation else []
    current_dir = Path(cwd).expanduser()
    found.extend(_scan_command(command, current_dir if current_dir.exists() else Path(".")))
    sources = list(dict.fromkeys(label for label, hits in found if hits))
    return _verdict({rule for _, hits in found for rule in hits}, sources)


def git_hook(name: str, args: list[str]) -> int:
    """Run as a Git hook, so that the check does not depend on the program that calls Git."""
    repo_dir = Path(".")
    try:
        if name == "pre-commit":
            found = scan_staged(repo_dir)
        elif name == "commit-msg":
            text = Path(args[0]).read_text(encoding="utf-8", errors="replace")
            found = scan_text(text.split(SCISSORS, 1)[0])
        else:
            found = scan_pushed_refs(repo_dir, sys.stdin.read().splitlines(), args[0] if args else "")
    except (OSError, IndexError, subprocess.SubprocessError):
        print(f"leak-guard: {name} scan failed; blocked", file=sys.stderr)
        return 1
    allowed, reason = _verdict(found, [name])
    if not allowed:
        print(reason, file=sys.stderr)
    return 0 if allowed else 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) >= 2 and args[0] == "--git" and args[1] in GIT_HOOKS:
        return git_hook(args[1], args[2:])
    return run_hook(args, __doc__, evaluate)


if __name__ == "__main__":
    raise SystemExit(main())
