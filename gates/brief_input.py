"""What an outside model may see of a diff, and the local brief when no model answers."""

from __future__ import annotations

import re

MAX_FILES = 20
MAX_PATCH_CHARS = 1800
MAX_TOTAL_CHARS = 12000

# Order matters: a whole key block first, then named secrets, then bare identifiers.
_REDACTIONS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL), "[KEY]"),
    (re.compile(r"(?i)\b(bearer|token|secret|password|api[_-]?key)\b(\s*[:=]\s*['\"]?)([^\s'\",;]{6,})"), r"\1\2[REDACTED]"),
    (re.compile(r"\b(?:gh[a-z]_|github_pat_|sk-|AIza|xox[a-z]-)[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE), "[ID]"),
    (re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", re.IGNORECASE), "[ID]"),
    (re.compile(r"\bprojects/\d{6,}"), "projects/[ID]"),
    (re.compile(r"\b(gs:/{2})[^\s\"'`),;/]+"), r"\1<bucket>"),
    (re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), "[IP]"),
    (re.compile(r"(?<!\w)(?:\d{17}[\dXx]|1[3-9]\d{9})(?!\w)"), "[PERSONAL]"),
)

# The first matching kind describes a file; the card names at most three kinds.
_KINDS = (
    (re.compile(r"^\.github/workflows/"), "自动化流程"),
    (re.compile(r"(?:^|/)(?:governance|authority)/|(?:^|/)CODEOWNERS$|policy[^/]*\.json$"), "治理规则"),
    (re.compile(r"(?:^|/)tests?/|(?:^|/)test[_-]|[._-]test\.|_test\."), "测试"),
    (re.compile(r"\.(?:md|txt|rst)$"), "文档"),
    (re.compile(r"(?:^|/)(?:package(?:-lock)?\.json|requirements[^/]*\.txt|poetry\.lock|uv\.lock|go\.(?:mod|sum))$"), "依赖版本"),
    (re.compile(r"\.(?:json|ya?ml|toml|ini|cfg|env)$|(?:^|/)wrangler\."), "配置"),
    (re.compile(r"\.(?:html|css|scss|vue|tsx|jsx|swift|svg)$"), "页面"),
)


def redact(text: str) -> str:
    """Remove credentials, cloud identifiers and personal data before a text leaves for a model."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def diff_excerpt(pr_files: list[dict]) -> str:
    """Return the redacted, shortened diff for the prompt."""
    chunks: list[str] = []
    budget = MAX_TOTAL_CHARS
    for f in pr_files[:MAX_FILES]:
        header = f"--- {f.get('filename') or ''} ({f.get('status') or 'modified'}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})"
        entry = f"{redact(header)}\n{redact(str(f.get('patch') or ''))[:MAX_PATCH_CHARS]}"[:budget]
        chunks.append(entry)
        budget -= len(entry)
        if budget <= 0:
            break
    return "\n".join(chunks).strip()


def local_brief(pr_files: list[dict], *, zh: bool) -> str:
    """Describe the change without a model, so a Chinese card never falls back to English text.

    Only the first point is written: the router has fixed texts for the worst case.
    """
    names = [str(f.get("filename") or "") for f in pr_files if f.get("filename")]
    if not zh or not names:
        return ""
    kinds = [next((kind for pattern, kind in _KINDS if pattern.search(name)), "程序代码") for name in names]
    ranked = sorted(dict.fromkeys(kinds), key=lambda kind: -kinds.count(kind))
    return f"改动了{'、'.join(ranked[:3])}{'等' if len(ranked) > 3 else ''}，共 {len(names)} 个文件（AI 说明暂缺）"
