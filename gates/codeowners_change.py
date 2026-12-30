"""CODEOWNERS change analysis for the tier classifier (last match wins)."""
from __future__ import annotations


def _parse_codeowners(text: str) -> list[tuple[str, set[str]]] | None:
    rules: list[tuple[str, set[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if not parts:
            continue
        pattern = parts[0]
        owners = set(parts[1:])
        rules.append((pattern, owners))
    return rules


def _pattern_could_override(narrow: str, broad: str) -> bool:
    if broad == "*":
        return True
    b = broad.lstrip("/").rstrip("/")
    n = narrow.lstrip("/").rstrip("/")
    return n == b or n.startswith(b + "/") or "*" in broad or "*" in narrow


def _is_removed_exact_path(pattern: str, removed_paths: set[str]) -> bool:
    if not removed_paths or any(ch in pattern for ch in "*?[") or pattern.endswith("/"):
        return False
    # Without a slash a pattern also matches files of that name in every other directory.
    return "/" in pattern and pattern.lstrip("/") in removed_paths


def without_stale_rules(base: str, head: str, trees: list) -> str:
    """The base CODEOWNERS without the dropped rules for one path that exists in none of the Git trees.

    Such a rule protects nothing, so removing it loosens nothing. Without complete trees every rule stays.
    """
    if not trees or not all(isinstance(t, dict) and t.get("truncated") is False and t.get("tree") for t in trees):
        return base
    kept = set(head.splitlines())
    known = {str(entry.get("path")) for tree in trees for entry in tree["tree"]}

    def stale(line: str) -> bool:
        pattern = (line.split() or [""])[0]
        exact = "/" in pattern.rstrip("/") and not any(ch in pattern for ch in "*?[\\#")
        return exact and pattern.strip("/") not in known

    return "\n".join(line for line in base.splitlines() if line in kept or not stale(line))


def _index_codeowners(
    base_rules: list[tuple[str, set[str]]], head_rules: list[tuple[str, set[str]]]
) -> tuple[dict[str, set[str]], dict[str, set[str]], str]:
    """Index rules by pattern in file order; the third value names a duplicate pattern, if any."""
    indexed: list[dict[str, set[str]]] = []
    for side, rules in (("base", base_rules), ("head", head_rules)):
        by_pattern: dict[str, set[str]] = {}
        for pat, owners in rules:
            if pat in by_pattern:
                return {}, {}, f"duplicate CODEOWNERS pattern `{pat}` in {side}"
            by_pattern[pat] = set(owners)
        indexed.append(by_pattern)
    return indexed[0], indexed[1], ""


def _codeowners_reorder_loosening(
    base_by_pattern: dict[str, set[str]], head_by_pattern: dict[str, set[str]]
) -> str:
    """Why a reorder of existing rules drops effective owners, or '' when it does not.

    A rule moved later can take precedence over either a parent or a child.
    """
    base_index = {pat: i for i, pat in enumerate(base_by_pattern)}
    common = [pat for pat in head_by_pattern if pat in base_index]
    max_index = -1
    for i, later in enumerate(common):
        # Skip the pairwise scan if this rule still follows every preceding rule.
        if base_index[later] > max_index:
            max_index = base_index[later]
            continue
        for earlier in common[:i]:
            if base_index[earlier] < base_index[later]:
                continue
            if head_by_pattern[earlier].issubset(head_by_pattern[later]):
                continue
            if _pattern_could_override(earlier, later) or _pattern_could_override(later, earlier):
                return f"CODEOWNERS reordered rule `{later}` could override `{earlier}` without retaining existing owners"
    return ""


def _codeowners_removed_loosening(
    base_by_pattern: dict[str, set[str]],
    head_by_pattern: dict[str, set[str]],
    removed_paths: set[str],
) -> str:
    """Why a removed pattern or owner loosens review, or '' when none does."""
    for pat, old_owners in base_by_pattern.items():
        if pat not in head_by_pattern:
            if not old_owners or _is_removed_exact_path(pat, removed_paths):
                continue
            return f"CODEOWNERS removed pattern `{pat}`"
        if old_owners - head_by_pattern[pat]:
            return f"CODEOWNERS removed owner(s) from `{pat}`"
    return ""


def _codeowners_new_rule_loosening(
    base_rules: list[tuple[str, set[str]]],
    head_rules: list[tuple[str, set[str]]],
    base_by_pattern: dict[str, set[str]],
) -> str:
    """Why a newly added rule loosens review, or '' when none does.

    Last matching rule wins in CODEOWNERS: a newly added rule must retain all owners
    of any broader existing rule it could override, and of any narrower one listed above it.
    """
    listed_above: set[str] = set()
    for pat, new_owners in head_rules:
        if pat in base_by_pattern:
            listed_above.add(pat)
            continue
        for bpat, bowners in base_rules:
            covers = _pattern_could_override(pat, bpat) or (bpat in listed_above and _pattern_could_override(bpat, pat))
            if covers and not bowners.issubset(new_owners):
                return f"CODEOWNERS new rule `{pat}` could override `{bpat}` without retaining existing owners"
    return ""


def analyze_codeowners_change(
    base_text: str | None,
    head_text: str | None,
    *,
    removed_files: set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[str, list[str]]:
    """Classify a CODEOWNERS change; accounts for last-match-wins and ownerless exemptions."""
    if not isinstance(base_text, str) or not isinstance(head_text, str):
        return "uncertain", ["missing base or head CODEOWNERS content"]
    base_rules = _parse_codeowners(base_text)
    head_rules = _parse_codeowners(head_text)
    if base_rules is None or head_rules is None:
        return "uncertain", ["unparsable CODEOWNERS syntax"]
    removed_paths = {str(p).lstrip("/") for p in (removed_files or ()) if str(p).strip()}
    base_by_pattern, head_by_pattern, duplicate = _index_codeowners(base_rules, head_rules)
    if duplicate:
        return "uncertain", [duplicate]
    if base_rules == head_rules:
        return "noop", []

    removed = _codeowners_removed_loosening(base_by_pattern, head_by_pattern, removed_paths)
    if removed:
        return "loosen", [removed]

    reordered = _codeowners_reorder_loosening(base_by_pattern, head_by_pattern)
    if reordered:
        return "loosen", [reordered]

    overriding = _codeowners_new_rule_loosening(base_rules, head_rules, base_by_pattern)
    if overriding:
        return "loosen", [overriding]
    return "tighten", []
