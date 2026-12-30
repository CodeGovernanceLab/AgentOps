#!/usr/bin/env python3
"""Pre-tool cloud naming and browser-isolation guard hook.

Enforces central cloud governance rules before CLI resource creation and before
built-in browser subagent calls targeting cloud admin consoles:
  1. CLI (`run_command` / `Bash` / `run_shell_command`): validates naming for
     GCP projects, service accounts, Cloud Run services/jobs, Cloudflare
     D1/KV/R2/Pages, and Azure resource groups (lowercase ASCII + hyphens,
     no date suffixes, dynamic date expressions, or throwaway labels).
  2. Browser (`invoke_subagent` / `send_message`): blocks creating base cloud
     projects/resources via web UI, validates OAuth/token names against the
     full slug standard, enforces fail-closed project isolation on GCP
     Console, and blocks plaintext secret echoing in initial and follow-up
     browser prompts.
  3. Browser tools called directly (`mcp__playwright__*`, Claude in Chrome, the
     built-in browser, `playwright-cli`): the same console rules for addresses
     and for descriptions of the element to act on. Typed text is not judged.
"""

from __future__ import annotations

from cloud_browser import inspect_browser_prompt
from cloud_cli import inspect_cli_command
from guard_tools import BROWSER_CLI_RE, BROWSER_TOOL_RE, extract_tool_context, inspect_browser_call
from hook_reply import run_hook


def _browser_verdict(violations: list[str], approval: str) -> tuple[bool, str]:
    if not violations:
        return True, ""
    return False, (
        "Blocked cloud-console browser action by cloud-naming-guard: "
        + ", ".join(violations)
        + ". Follow CodeGovernanceLab/CloudDeployKit/docs/cloud-governance-standard.md "
        "(CLI-first isolated projects, lowercase hyphenated names without date suffixes, "
        + approval
        + ", no secret echo)."
    )


def _subagent_prompt(tool_name: str, args: dict) -> str | None:
    """Return the prompt for a browser subagent, or None for any other tool."""
    if tool_name not in ("invoke_subagent", "send_message"):
        return None
    if tool_name == "invoke_subagent":
        sub_type = str(args.get("TypeName") or args.get("typeName") or "")
        if sub_type and sub_type.lower() != "browser":
            return ""
    return str(args.get("Prompt") or args.get("Message") or args.get("prompt") or "")


def evaluate(payload: dict, host: str) -> tuple[bool, str]:
    """Evaluate a pre-tool hook payload. Returns (allowed, reason)."""
    tool_name, args, cwd = extract_tool_context(payload, host)

    # Browser subagent dispatch or follow-up message
    prompt = _subagent_prompt(tool_name, args)
    if prompt is not None:
        return _browser_verdict(
            inspect_browser_prompt(prompt, cwd),
            "project-scoped reuse-approved:<project-id> when workspace cannot be matched",
        )

    # Direct browser tool, or a browser driven from the shell
    command = str(args.get("CommandLine") or args.get("command") or "")
    if BROWSER_TOOL_RE.search(tool_name) or BROWSER_CLI_RE.search(command):
        allowed, reason = _browser_verdict(
            inspect_browser_call(args, cwd, inspect_browser_prompt),
            "CLOUD_GUARD_APPROVED_PROJECTS=<project-id> set by the user when workspace cannot be matched",
        )
        if not allowed:
            return allowed, reason

    # Shell CLI execution
    violations = inspect_cli_command(command)
    if not violations:
        return True, ""
    return False, (
        "Blocked cloud resource creation by cloud-naming-guard: "
        + ", ".join(violations)
        + ". Use clean lowercase hyphenated semantic names (<domain>-<app>[-<component>]) "
        "without date suffixes or temporary labels."
    )


def main(argv: list[str] | None = None) -> int:
    return run_hook(argv, __doc__, evaluate)


if __name__ == "__main__":
    raise SystemExit(main())
