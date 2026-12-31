"""One small clean-up a week: remove the longest copied block of one repository.

New copies are named on the pull request that adds them (PrGovernance `copy_ratchet.py`).
This works on the old ones, one a week over all repositories that ask for it with
`"weekly_cleanup": true` in their `autoland.json`. It runs in the scheduled `Builder autofix`
poll, after the review follow-up had nothing to do.

- Repositories take turns: the one that waited longest is next.
- The attempt is written into a log issue of that repository before the agent starts, so a
  block is never tried twice. Without AI quota the note is removed again.
- The change is refused unless the copy is really gone and no other copy appeared. The size
  and path limits of `weekly_fix` apply, and the pull request passes the normal checks.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gates import weekly_fix as wf

LOG_TITLE = "Weekly structure clean-up log"
NOTE_RE = re.compile(r"<!-- cleanup ([0-9a-f]{16}) -->")
INTERVAL_DAYS = 7
MIN_LINES, MAX_BLOCK_LINES = 10, 60
POLICY_PATHS = (".github/governance/autoland.json", "governance/autoland.json")


@dataclass(frozen=True)
class Copy:
    path: str
    line: int
    other: str
    other_line: int
    length: int
    text: str

    @property
    def key(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()[:16]


def _ratchet(folder: str):
    """Load the shared copy check from the pinned PrGovernance checkout."""
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import copy_ratchet
    return copy_ratchet


def read_tree(ratchet, root: Path) -> dict[str, list[tuple[int, str]]]:
    """Return the meaningful lines of each production file in a working tree."""
    files = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if (rel.startswith(".git/") or path.suffix.lower() not in ratchet.CODE_EXTS or path.is_symlink()
                or not path.is_file() or ratchet.is_ignored_path(rel) or ratchet.is_test_path(rel)):
            continue
        files[rel] = ratchet.meaningful_lines(path.read_text(encoding="utf-8", errors="replace"))
    return files


def _places(files: dict) -> dict[str, list[tuple[str, int]]]:
    """Return where each run of MIN_LINES lines stands, for runs that stand more than once."""
    places = defaultdict(list)
    for path, lines in files.items():
        for start in range(len(lines) - MIN_LINES + 1):
            text = "\n".join(line for _number, line in lines[start:start + MIN_LINES])
            if len(text) >= 200:
                places[text].append((path, start))
    return {text: found for text, found in places.items() if len(found) > 1}


def copied_runs(files: dict) -> dict[str, int]:
    """Return how often each copied run of MIN_LINES lines stands in the tree."""
    return {text: len(found) for text, found in _places(files).items()}


def _grow(files: dict, one: tuple[str, int], two: tuple[str, int]) -> int:
    """Return how many lines are equal from both starts on, without overlapping."""
    first, second = files[one[0]][one[1]:], files[two[0]][two[1]:]
    limit = two[1] - one[1] if one[0] == two[0] else len(first)
    length = 0
    while length < min(limit, len(first), len(second)) and first[length][1] == second[length][1]:
        length += 1
    return length


def find_copies(files: dict) -> list[Copy]:
    """Return the copied blocks an unattended agent may handle, longest first."""
    found = []
    for spots in _places(files).values():
        one = spots[0]
        for two in spots[1:]:
            before = [files[path][start - 1][1] if start else None for path, start in (one, two)]
            if before[0] is not None and before[0] == before[1]:
                continue  # the middle of a longer block
            length = _grow(files, one, two)
            if not MIN_LINES <= length <= MAX_BLOCK_LINES or wf.off_limits(one[0]) or wf.off_limits(two[0]):
                continue
            text = "\n".join(line for _number, line in files[one[0]][one[1]:one[1] + length])
            found.append(Copy(one[0], files[one[0]][one[1]][0], two[0], files[two[0]][two[1]][0], length, text))
    return sorted(found, key=lambda copy: (-copy.length, copy.path, copy.line, copy.other))


def wants_cleanup(gh, repo: str, base: str) -> bool:
    for path in POLICY_PATHS:
        data = gh.get(f"/repos/{repo}/contents/{path}?ref={base}")
        if isinstance(data, dict) and data.get("content"):
            try:
                return json.loads(base64.b64decode(data["content"])).get("weekly_cleanup") is True
            except (ValueError, AttributeError):
                return False
    return False


def read_log(gh, repo: str, me: str) -> tuple[int | None, list[dict]]:
    """Return the number of the log issue and the notes the autofix App wrote there."""
    login = f"{me}[bot]"
    for issue in gh.pages(f"/repos/{repo}/issues?state=all&creator={login}"):
        if issue.get("title") == LOG_TITLE and (issue.get("user") or {}).get("login") == login:
            notes = gh.pages(f"/repos/{repo}/issues/{issue['number']}/comments")
            return issue["number"], [note for note in notes if (note.get("user") or {}).get("login") == login
                                     and NOTE_RE.search(str(note.get("body") or ""))]
    return None, []


def _last(notes: list[dict]) -> str:
    return max((str(note.get("created_at") or "") for note in notes), default="")


def _note(gh, repo: str, number: int | None, copy: Copy) -> tuple[int, int] | None:
    """Write the attempt down and return (issue, comment), or None when that is not possible."""
    if number is None:
        body = ("The weekly clean-up of copied code writes each attempt here, so that no block is tried twice. "
                "Nothing to do. Set `weekly_cleanup` to false in `autoland.json` to stop it.")
        status, issue = gh.call("POST", f"/repos/{repo}/issues", {"title": LOG_TITLE, "body": body})
        if status not in wf.DONE or not isinstance(issue, dict):
            return None
        number = issue["number"]
        gh.call("PATCH", f"/repos/{repo}/issues/{number}", {"state": "closed"})
    text = (f"<!-- cleanup {copy.key} -->\n{copy.length} equal lines: `{copy.path}:{copy.line}` and "
            f"`{copy.other}:{copy.other_line}`")
    status, comment = gh.call("POST", f"/repos/{repo}/issues/{number}/comments", {"body": text})
    return (number, comment["id"]) if status in wf.DONE and isinstance(comment, dict) else None


def build_job(ratchet, copy: Copy, runs_before: dict[str, int]) -> wf.Job:
    where = f"`{copy.path}` from line {copy.line} and `{copy.other}` from line {copy.other_line}"
    prompt = "\n".join([
        f"The same {copy.length} lines of code stand in {where}. Remove this copy.", "", "Rules:",
        "- Read AGENTS.md in this repository before editing.",
        "- Put the shared part into one function or module and use it from both places. Follow the existing structure "
        "and import directions; prefer a module that both files already use.",
        "- The behaviour must stay exactly the same: values, errors, order of effects, logging and public names.",
        "- If the two places are meant to change separately, or a shared version needs flags to tell them apart, "
        "change nothing.",
        f"- Change at most {wf.MAX_FILES} files and {wf.MAX_LINES} lines in total. Do not delete or rename files.",
        "- Do not weaken, skip or delete a test. Add one for the shared part when none covers it.",
        "- Do not touch workflows, governance files, dependencies, lock files, data or trading paths.",
        "- Run the repository's local checks. Only edit files: do not commit, push or call GitHub.", "",
    ])
    body = "\n".join([
        "## AI assistance", "- Model / agent: AgentOps weekly structure clean-up (unattended)", "",
        "## What changed", f"- Removes one copy of {copy.length} equal lines: {where}.", "",
        "## How verified", "- A program compared the code before and after: this copy is gone and no other "
        "copy appeared. The checks on this pull request are the evidence that the behaviour is the same.", "",
        "## Why", "- Copied code has to be corrected in every place. One small clean-up a week removes the old copies.", "",
        "## Risk", f"- Small by construction: at most {wf.MAX_FILES} files and {wf.MAX_LINES} lines, and no workflow, "
        "governance, dependency, data or trading paths.", "",
        "## Owner Decision", "- None expected. Close the pull request if the change is not wanted; it will not be tried "
        "again.", "",
    ])

    def problem(tree: Path) -> str:
        files = read_tree(ratchet, tree)
        runs = copied_runs(files)
        if any(count > runs_before.get(text, 0) for text, count in runs.items()):
            return "adds another copy"
        if sum(runs.values()) >= sum(runs_before.values()):
            return "does not reduce the copied code"
        return "leaves the copy in place" if any(found.key == copy.key for found in find_copies(files)) else ""

    return wf.Job(prompt, "refactor: share code that stood in two places", body, problem)


def _checkout(worker, gh, repo: str, base: str) -> tuple[Path, Path]:
    sha = (gh.get(f"/repos/{repo}/commits/{base}") or {}).get("sha") or ""
    return worker._prepare_worktree(repo, base, sha, "agentops-structure-scan")


def _pick(worker, ratchet, gh, repo: str, base: str, tried: set[str]) -> tuple[Copy, dict[str, int]] | None:
    mirror, tree = _checkout(worker, gh, repo, base)
    try:
        files = read_tree(ratchet, tree)
    finally:
        worker._cleanup_worktree(mirror, tree)
    copy = next((found for found in find_copies(files) if found.key not in tried), None)
    return (copy, copied_runs(files)) if copy else None


def _clean(worker, ratchet, row, picked: tuple[Copy, dict[str, int]], now: datetime) -> str:
    _last_time, repo, gh, base, _shown, number, _notes = row
    copy, runs = picked
    noted = _note(gh, repo, number, copy)
    if noted is None:
        return "no write access"
    result, detail = wf.attempt(worker, gh, repo, base, f"{wf.STRUCTURE_PREFIX}{now:%Y-%m-%d}",
                                build_job(ratchet, copy, runs))
    path = f"/repos/{repo}/issues/comments/{noted[1]}"
    if result == "no_supply":
        gh.call("DELETE", path)
    else:
        note = f"<!-- cleanup {copy.key} -->\n`{copy.path}:{copy.line}` and `{copy.other}:{copy.other_line}`: {detail}"
        gh.call("PATCH", path, {"body": note})
    return detail


def _queue(worker) -> list[tuple]:
    rows = []
    for gh, repo, base, shown in wf.repositories(worker):
        try:
            if wants_cleanup(gh, repo, base):
                number, notes = read_log(gh, repo, worker.autofix)
                rows.append((_last(notes), repo, gh, base, shown, number, notes))
        except Exception as err:  # one unreadable repository must not stop the others
            worker.out(f"structure clean-up: {shown}: not read ({type(err).__name__})")
    return sorted(rows, key=lambda row: row[:2])


def run(worker, *, env=None, now: datetime | None = None) -> None:
    """Handle at most one copied block in seven days over all repositories."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    folder = env.get("AGENTOPS_COPY_RATCHET_DIR") or ""
    if not folder or worker.dry or env.get("GITHUB_EVENT_NAME") != "schedule" or not worker.runner:
        return
    rows = _queue(worker)
    since = (now - timedelta(days=INTERVAL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not rows or max(row[0] for row in rows) > since:
        return
    ratchet = _ratchet(folder)
    for row in rows:
        _last_time, repo, gh, base, shown, _number, notes = row
        tried = {NOTE_RE.search(note["body"]).group(1) for note in notes}
        try:
            picked = _pick(worker, ratchet, gh, repo, base, tried)
            if picked is None:
                continue
            detail = _clean(worker, ratchet, row, picked, now)
        except (RuntimeError, OSError) as err:
            worker.out(f"structure clean-up: {shown}: failed ({type(err).__name__})")
            return
        worker.out(f"structure clean-up: {shown}: {detail if shown == repo else 'handled'}")
        if detail != "no write access":
            return
