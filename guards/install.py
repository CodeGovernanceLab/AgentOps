#!/usr/bin/env python3
"""Install the guards once on this machine and register them with its coding tools.

    python3 guards/install.py            shows what would change
    python3 guards/install.py --apply    writes it, with a backup of every changed file

The scripts go into one directory that every tool shares. What differs between
tools (where the settings are, how a hook is written) is only in tools.json; a
new tool is a new entry there. A tool without an entry, or without hooks of its
own, is covered by the Git hooks, which call `leak_guard.py --git ...`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
TOOLS = json.loads((SOURCE / "tools.json").read_text(encoding="utf-8"))
GUARDS = ("leak_guard", "cloud_naming_guard")


def scripts() -> list[Path]:
    return [path for path in sorted(SOURCE.glob("*.py")) if path.name != Path(__file__).name]


def tool_home(tool: dict, user_home: Path) -> Path:
    configured = os.environ.get(tool.get("home_env", ""), "")
    return Path(configured).expanduser() if configured else user_home / tool["home"]


def _is_guard(entry: object, guard: str) -> bool:
    return isinstance(entry, dict) and f"{guard}.py" in str(entry.get("command", ""))


def _typed(value: object, kind: type, name: str) -> object:
    if not isinstance(value, kind):
        raise ValueError(f"expected {name} to be a {kind.__name__}")
    return value


def _merge_groups(data: dict, tool: dict, commands: dict[str, str]) -> None:
    """Claude and Codex: groups with a matcher, each with a list of hooks."""
    hooks = _typed(data.setdefault("hooks", {}), dict, "hooks")
    groups = _typed(hooks.setdefault(tool["event"], []), list, tool["event"])
    for matcher in tool["matchers"]:
        group = next((g for g in groups if isinstance(g, dict) and g.get("matcher") == matcher), None)
        if group is None:
            group = {"matcher": matcher, "hooks": []}
            groups.append(group)
        entries = _typed(group.setdefault("hooks", []), list, f"hooks of {matcher}")
        for guard, command in commands.items():
            entry = {"type": "command", "command": command, "timeout": tool["timeout"]}
            _replace_or_add(entries, guard, entry)


def _merge_flat(data: dict, tool: dict, commands: dict[str, str]) -> None:
    """Cursor: one list of commands per event."""
    data.setdefault("version", 1)
    hooks = _typed(data.setdefault("hooks", {}), dict, "hooks")
    entries = _typed(hooks.setdefault(tool["event"], []), list, tool["event"])
    for guard, command in commands.items():
        _replace_or_add(entries, guard, {"command": command, "timeout": tool["timeout"], "failClosed": True})


def _merge_named(data: dict, tool: dict, commands: dict[str, str]) -> None:
    """Antigravity: one named block per guard."""
    for guard, command in commands.items():
        hook = {"type": "command", "command": command, "timeout": tool["timeout"]}
        data[guard.replace("_", "-")] = {
            tool["event"]: [{"matcher": matcher, "hooks": [hook]} for matcher in tool["matchers"]]
        }


def _replace_or_add(entries: list, guard: str, entry: dict) -> None:
    """Keep exactly one entry per guard, in its old place."""
    places = [idx for idx, old in enumerate(entries) if _is_guard(old, guard)]
    if places:
        entries[places[0]] = entry
        for idx in reversed(places[1:]):
            del entries[idx]
    else:
        entries.append(entry)


FORMATS = {"groups": _merge_groups, "flat": _merge_flat, "named": _merge_named}


def merged_config(path: Path, name: str, guards_dir: Path) -> bytes:
    """Return the tool's settings with the guards registered; other settings stay."""
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    data = _typed(json.loads(raw) if raw.strip() else {}, dict, str(path))
    commands = {
        guard: f"python3 {shlex.quote(str(guards_dir / f'{guard}.py'))} --host {name}" for guard in GUARDS
    }
    FORMATS[TOOLS[name]["format"]](data, TOOLS[name], commands)
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def write(path: Path, content: bytes, mode: int, backups: Path, apply: bool) -> str:
    """Write one file atomically and return what happened."""
    if path.is_symlink() or path.is_dir():
        raise ValueError(f"{path} is a link or a directory; left alone")
    exists = path.exists()
    if exists and path.read_bytes() == content:
        return "unchanged"
    if not apply:
        return "would update" if exists else "would install"
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        mode = path.stat().st_mode & 0o777
        backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(path, backups / "-".join(path.parts[-3:]))
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return "updated" if exists else "installed"


def missing_rules(path: Path) -> list[str]:
    """Return the shared rules a tool's own rule file does not have word for word."""
    shared = (SOURCE / "rules/agents-portable.md").read_text(encoding="utf-8").splitlines()
    own = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [line for line in shared if line.startswith("- ") and line not in own]


def report_rules(user_home: Path, tools: list[str]) -> list[str]:
    """Report only: the rule files hold rules of the machine too and are never changed."""
    paths = [tool_home(TOOLS[name], user_home) / TOOLS[name]["rules"] for name in tools if "rules" in TOOLS[name]]
    counts = [(path, len(missing_rules(path))) for path in paths]
    return [f"{path}: {count} shared rules missing or worded differently" for path, count in counts if count]


def install(user_home: Path, guards_dir: Path, tools: list[str], apply: bool) -> list[str]:
    """Install scripts and settings. All settings are prepared before anything is written."""
    configs = []
    for name in tools:
        path = tool_home(TOOLS[name], user_home) / TOOLS[name]["config"]
        configs.append((path, merged_config(path, name, guards_dir), 0o600))
    # The entry points go last: they import the others.
    sources = sorted(scripts(), key=lambda path: path.stem in GUARDS)
    files = [(guards_dir / path.name, path.read_bytes(), 0o755) for path in sources]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backups = guards_dir.parent / "backups" / f"guards-{stamp}"
    return [f"{path}: {write(path, content, mode, backups, apply)}" for path, content, mode in [*files, *configs]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the changes")
    parser.add_argument("--tool", action="append", choices=sorted(TOOLS), help="default: every tool found here")
    parser.add_argument("--dest", type=Path, help="directory of the scripts")
    args = parser.parse_args(argv)
    home = Path.home()
    guards_dir = args.dest or home / ".config" / "agentops" / "guards"
    tools = args.tool or [name for name, tool in TOOLS.items() if tool_home(tool, home).is_dir()]
    try:
        done = install(home, guards_dir.expanduser().absolute(), tools, args.apply)
        print("\n".join([*done, *report_rules(home, tools)]))
    except (OSError, ValueError) as exc:
        print(f"install failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
