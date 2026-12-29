"""The changed files of a pull request, once GitHub has listed all of them."""
from __future__ import annotations

# GitHub.pages() stops after this many entries. A longer list never becomes complete.
LIST_LIMIT = 1000
EMPTY = "the pull request changes no file; close it or push the missing change"
INCOMPLETE = "GitHub has not listed all changed files yet"


def settled_files(coord, gh, repo: str, n: int, pr: dict) -> tuple[list[dict], str]:
    """(files, what to wait for or "").

    GitHub counts and lists the files of a new head a little later than it reports the head. Without
    the list nobody can judge the change, so ask again instead of sending the Owner a card about it.
    """
    path = f"/repos/{repo}/pulls/{n}"
    files = gh.pages(f"{path}/files") or []
    for delay in (*coord.mergeable_retry_delays, None):
        count = pr.get("changed_files")
        if type(count) is not int or count > LIST_LIMIT or files and len(files) == count:
            return files, ""
        if delay is None:
            break
        coord._sleep(delay)
        fresh = gh.get(path) or {}
        if (fresh.get("head") or {}).get("sha") != pr["head"]["sha"]:
            return files, "a new commit arrived"
        pr["changed_files"] = fresh.get("changed_files")
        files = gh.pages(f"{path}/files") or []
    return files, INCOMPLETE if files or pr["changed_files"] else EMPTY
