"""What the guard hooks must check in a command or tool call.

Shared by cloud_naming_guard.py and leak_guard.py and installed next to them.
This module only finds texts, files and addresses; the guards judge them.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

# MCP tools that send something out, e.g. mcp__github__create_issue or mcp__mail__send_message.
MCP_WRITE_RE = re.compile(
    r"^mcp_.*[_-](?:create|send|update|add|post|publish|upload|comment|reply|write|push|edit|draft|insert|append|batch)"
    r"(?=[_-]|(?-i:[A-Z])|$)",
    re.IGNORECASE,
)
# Browser tools belong to cloud_naming_guard.py; the session tools stay inside the user's own account.
MCP_EXEMPT_RE = re.compile(r"^mcp_.*(?:browser|playwright|chrome|puppeteer)|^mcp__claude-code-remote__", re.IGNORECASE)
MCP_GITHUB_RE = re.compile(r"^mcp_.*github", re.IGNORECASE)
CURL_DATA_FLAGS = ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "--form")
CURL_SHORT_DATA_FLAGS = ("-d", "-F")
GH_API_FIELD_FLAGS = ("--field", "--raw-field")
GH_API_SHORT_FIELD_FLAGS = ("-f", "-F")
BROWSER_TOOL_RE = re.compile(r"^mcp_.*(?:browser|playwright|chrome|puppeteer)", re.IGNORECASE)
BROWSER_CLI_RE = re.compile(r"(?:^|[;&|\s/])playwright(?:-cli|_cli\.sh)\b")
CONSOLE_CREATE_URL_RE = re.compile(
    r"https?://console\.cloud\.google\.com/(?:projectcreate|[^\s\"'?#]*/create)\b"
    r"|https?://portal\.azure\.com/[^\s\"']*#create/",
    re.IGNORECASE,
)
HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
DESCRIPTION_KEYS = frozenset({"element", "description", "prompt", "instruction", "query"})


def collect_strings(value: object, key: str = "") -> list[tuple[str, str]]:
    """Return every (key, string) pair inside nested tool arguments."""
    if isinstance(value, str):
        return [(key, value)]
    if isinstance(value, dict):
        return [pair for k, v in value.items() for pair in collect_strings(v, str(k))]
    if isinstance(value, list):
        return [pair for item in value for pair in collect_strings(item, key)]
    return []


def mcp_write_texts(tool_name: str, args: object) -> list[str]:
    """Return the texts an MCP tool would send to a service; empty for reading tools."""
    if MCP_EXEMPT_RE.search(tool_name) or not MCP_WRITE_RE.search(tool_name):
        return []
    return [text for _, text in collect_strings(args)]


def inspect_browser_call(args: dict, cwd: str, inspect: Callable[[str, str], list[str]]) -> list[str]:
    """Inspect a direct browser tool call: its addresses and element descriptions.

    A tool call has no prose in which to name an approved project, so the
    approval comes from CLOUD_GUARD_APPROVED_PROJECTS (comma-separated IDs).
    """
    pairs = collect_strings(args)
    urls = [url for _, text in pairs for url in HTTP_URL_RE.findall(text)]
    descriptions = [text for key, text in pairs if key.lower() in DESCRIPTION_KEYS]
    approved = [
        f"reuse-approved: {item.strip()}"
        for item in os.environ.get("CLOUD_GUARD_APPROVED_PROJECTS", "").split(",")
        if item.strip()
    ]
    violations = inspect("\n".join([*urls, *descriptions, *approved]), cwd)
    if any(CONSOLE_CREATE_URL_RE.search(url) for url in urls):
        violations.append("no-browser-infra-create(use-cli-instead)")
    return sorted(set(violations))


def _first(source: dict, *keys: str) -> object:
    """Return the first value that is not empty."""
    return next((source[key] for key in keys if source.get(key)), None)


def extract_tool_context(payload: dict, host: str) -> tuple[str, dict, str]:
    """Extract (tool_name, args_dict, cwd) across supported host hook schemas.

    Antigravity nests tool name and args under toolCall.{name,args}. Claude,
    Codex, and Gemini use tool_name + tool_input. Cursor's beforeShellExecution
    puts command at the top level.
    """
    cwd = str(payload.get("cwd") or ".")
    tool_name = str(_first(payload, "tool_name", "toolName") or "")
    args = _first(payload, "tool_input", "toolInput")
    tool_call = payload.get("toolCall")
    if host == "antigravity" and isinstance(tool_call, dict) and tool_call:
        tool_name = str(tool_call.get("name") or tool_name)
        args = tool_call.get("args") or args
        return tool_name, args if isinstance(args, dict) else {}, cwd
    if isinstance(args, dict):
        return tool_name, args, cwd
    command = payload.get("command")
    return tool_name, {"command": command} if isinstance(command, str) and command else {}, cwd


def extract_flag_files(
    args: list[str],
    current_dir: Path,
    *,
    long_flags: tuple[str, ...],
    short_flags: tuple[str, ...],
) -> list[Path]:
    """Return file paths supplied via file-input CLI flags."""
    paths: list[Path] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        raw_val: str | None = None
        if tok in long_flags or tok in short_flags:
            if idx + 1 < len(args):
                raw_val = args[idx + 1]
                idx += 2
            else:
                idx += 1
        elif any(tok.startswith(flag + "=") for flag in (*long_flags, *short_flags)):
            raw_val = tok.split("=", 1)[1]
            idx += 1
        elif any(tok.startswith(flag) and len(tok) > len(flag) for flag in short_flags):
            for flag in short_flags:
                if tok.startswith(flag):
                    raw_val = tok[len(flag) :]
                    break
            idx += 1
        else:
            idx += 1
            continue
        if raw_val and raw_val != "-":
            candidate = Path(raw_val).expanduser()
            paths.append(candidate if candidate.is_absolute() else (current_dir / candidate))
    return paths


def published_files(tokens: list[str], current_dir: Path) -> list[Path]:
    """Return the files whose content a gh pr|issue|release|gist command publishes."""
    if len(tokens) < 3 or tokens[0] != "gh":
        return []
    if tokens[1] == "gist" and tokens[2] in ("create", "edit"):
        return [current_dir / Path(tok).expanduser() for tok in tokens[3:] if not tok.startswith("-")]
    if tokens[1] not in ("pr", "issue", "release") or tokens[2] not in ("create", "edit", "comment", "review"):
        return []
    return extract_flag_files(
        tokens[3:],
        current_dir,
        long_flags=("--body-file", "--notes-file"),
        short_flags=("-F",),
    )


def _flag_values(args: list[str], long_flags: tuple[str, ...], short_flags: tuple[str, ...]) -> list[str]:
    """Return the values of the given flags, in every spelling (-d x, -dx, --data=x)."""
    values: list[str] = []
    for idx, tok in enumerate(args):
        if tok in long_flags or tok in short_flags:
            values.extend(args[idx + 1 : idx + 2])
        elif tok.startswith(tuple(f"{flag}=" for flag in long_flags)):
            values.append(tok.split("=", 1)[1])
        elif not tok.startswith("--") and tok.startswith(short_flags):
            values.append(tok[2:])
    return values


def upload_payloads(tokens: list[str], current_dir: Path) -> tuple[list[str], list[Path]]:
    """Return the (texts, files) that `curl` or `gh api` sends; the address is not included."""
    if tokens[0] == "curl":
        values = _flag_values(tokens[1:], CURL_DATA_FLAGS, CURL_SHORT_DATA_FLAGS)
        files = extract_flag_files(tokens[1:], current_dir, long_flags=("--upload-file",), short_flags=("-T",))
    else:
        values = _flag_values(tokens[2:], GH_API_FIELD_FLAGS, GH_API_SHORT_FIELD_FLAGS)
        files = extract_flag_files(tokens[2:], current_dir, long_flags=("--input",), short_flags=())
    texts: list[str] = []
    for value in values:  # @path or name=@path names a file
        name, sep, rest = value.partition("=")
        reference = value if value.startswith("@") else rest if sep and "@" not in name else ""
        if reference.startswith(("@", "<")):
            candidate = Path(reference[1:].split(";", 1)[0]).expanduser()
            files.append(candidate if candidate.is_absolute() else current_dir / candidate)
        else:
            texts.append(value)
    return texts, files
