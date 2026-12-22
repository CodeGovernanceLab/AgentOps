"""Keep private repositories out of output that anyone can read.

AgentOps is a public repository, so its run logs, step summaries and issues are public.
"""
from __future__ import annotations


def private_repositories(repositories: list[dict]) -> set[str]:
    """Names of repositories that are not known to be public."""
    return {str(r.get("full_name") or "") for r in repositories if r.get("private") is not False}


def without_private(private: set[str], *lists: list[dict]) -> list[list[dict]]:
    return [[item for item in items if item.get("repo") not in private] for items in lists]


def hidden_count(private: set[str], *lists: list[dict]) -> int:
    return sum(item.get("repo") in private for items in lists for item in items)


def public_note(text: str, hidden: int) -> str:
    """Say that something was left out, without saying what."""
    note = f"_{hidden} item(s) in private repositories are not listed here._" if hidden else ""
    return "\n\n".join(part for part in (text, note) if part)
