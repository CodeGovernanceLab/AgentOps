"""Split a shell command into its segments and unwrap the commands inside."""

from __future__ import annotations

from pathlib import Path

DOUBLE_SEPARATORS = ("&&", "||")
SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash"})
DIRECT_PKG_RUNNERS = frozenset({"npx", "bunx", "pnpx"})
SUBCMD_PKG_RUNNERS = {
    "pnpm": frozenset({"exec", "dlx"}),
    "npm": frozenset({"exec"}),
    "yarn": frozenset({"dlx", "exec"}),
}
ENV_VALUE_FLAGS = ("-u", "-C", "-S")
SUDO_VALUE_FLAGS = ("-u", "-g", "-p", "-h", "-C", "-r", "-t")
RUNNER_VALUE_FLAGS = ("-p", "--package", "-c", "--call")


def _separator_length(command: str, idx: int) -> int:
    """Return the length of the unquoted separator at idx, or 0."""
    if command[idx : idx + 2] in DOUBLE_SEPARATORS:
        return 2
    return 1 if command[idx] in ";\n|" else 0


def split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted command separators."""
    segments: list[str] = []
    start = idx = 0
    quote = ""
    while idx < len(command):
        ch = command[idx]
        if ch == "\\" and quote != "'":
            idx += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        else:
            width = _separator_length(command, idx)
            if width:
                segments.append(command[start:idx])
                idx += width
                start = idx
                continue
        idx += 1
    segments.append(command[start:])
    return [segment.strip() for segment in segments if segment.strip()]


def _skip_options(tokens: list[str], idx: int, value_flags: tuple[str, ...], *, assignments: bool) -> int:
    """Return the index of the first token after the options of a wrapper.

    `env` and `sudo` take assignments; package runners end their options with `--`.
    """
    while idx < len(tokens):
        arg = tokens[idx]
        if arg == "--" and not assignments:
            return idx + 1
        if arg in value_flags and idx + 1 < len(tokens):
            idx += 2
        elif arg.startswith("-") or (assignments and "=" in arg):
            idx += 1
        else:
            break
    return idx


def _nested_command(tokens: list[str]) -> str | None:
    """Return the script of `sh -c SCRIPT`, given the tokens after the shell."""
    for idx, arg in enumerate(tokens):
        if arg == "--":
            return None
        if arg.startswith("-") and "c" in arg[1:] and idx + 1 < len(tokens):
            return tokens[idx + 1]
    return None


def _after_wrapper(tokens: list[str], idx: int) -> int:
    """Return the index after one wrapper at idx, or idx when there is none."""
    base = Path(tokens[idx]).name
    if "=" in tokens[idx] and not tokens[idx].startswith("-"):
        return idx + 1
    if base == "env":
        return _skip_options(tokens, idx + 1, ENV_VALUE_FLAGS, assignments=True)
    if base == "sudo":
        return _skip_options(tokens, idx + 1, SUDO_VALUE_FLAGS, assignments=True)
    if base in DIRECT_PKG_RUNNERS:
        return _skip_options(tokens, idx + 1, RUNNER_VALUE_FLAGS, assignments=False)
    if tokens[idx + 1 : idx + 2] and tokens[idx + 1] in SUBCMD_PKG_RUNNERS.get(base, ()):
        return _skip_options(tokens, idx + 2, (), assignments=False)
    return idx


def strip_wrappers(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Strip env/sudo/package-runner wrappers and extract nested shell -c payloads."""
    idx = 0
    while idx < len(tokens):
        following = _after_wrapper(tokens, idx)
        if following == idx:
            break
        idx = following
    if idx < len(tokens) and Path(tokens[idx]).name in SHELL_WRAPPERS:
        nested = _nested_command(tokens[idx + 1 :])
        if nested is not None:
            return [], [nested]
    return tokens[idx:], []
