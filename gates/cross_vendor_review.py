"""Model vendor names, a redacted diff excerpt and one HTTP model call for the monthly code audit.

The results are advice: nothing here approves, blocks or merges a pull request.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
GEMINI_MODELS_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

_HARNESS_PREFIX_RE = re.compile(
    r"^(?:opencode-go/|opencode/|openrouter/|models/)+",
    re.I,
)

_VENDOR_ALIASES = {
    "openai": "openai",
    "chatgpt": "openai",
    "codex": "openai",
    "deepseek": "deepseek",
    "google": "google",
    "gemini": "google",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "zhipu": "zhipu",
    "zhipuai": "zhipu",
    "bigmodel": "zhipu",
    "glm": "zhipu",
    "moonshot": "moonshot",
    "moonshotai": "moonshot",
    "kimi": "moonshot",
    "minimax": "minimax",
    "xai": "xai",
    "grok": "xai",
    "alibaba": "alibaba",
    "qwen": "alibaba",
    "meta": "meta",
    "llama": "meta",
    "mistral": "mistral",
}

_MODEL_VENDOR_PATTERNS = (
    (re.compile(r"(?:^|[/:-])(?:gpt(?:[._-]|$)|o[134](?:[._-]|$)|codex|chatgpt)", re.I), "openai"),
    (re.compile(r"(?:^|[/:-])claude(?:[._-]|$)", re.I), "anthropic"),
    (re.compile(r"(?:^|[/:-])gemini(?:[._-]|$)", re.I), "google"),
    (re.compile(r"deepseek", re.I), "deepseek"),
    (re.compile(r"(?:^|[/:-])(?:chat)?glm(?:[._0-9-]|$)", re.I), "zhipu"),
    (re.compile(r"(?:^|[/:-])(?:kimi|moonshot)(?:[._0-9-]|$)", re.I), "moonshot"),
    (re.compile(r"(?:^|[/:-])minimax(?:[._0-9-]|$)", re.I), "minimax"),
    (re.compile(r"(?:^|[/:-])grok(?:[._0-9-]|$)", re.I), "xai"),
    (re.compile(r"(?:^|[/:-])qwen(?:[._0-9-]|$)", re.I), "alibaba"),
    (re.compile(r"(?:^|[/:-])llama(?:[._0-9-]|$)", re.I), "meta"),
    (re.compile(r"(?:^|[/:-])(?:mistral|mixtral|codestral)", re.I), "mistral"),
)

_HOST_VENDOR_PATTERNS = (
    (re.compile(r"(?:^|\.)openai\.com$", re.I), "openai"),
    (re.compile(r"(?:^|\.)deepseek\.com$", re.I), "deepseek"),
    (re.compile(r"(?:^|\.)googleapis\.com$", re.I), "google"),
    (re.compile(r"(?:^|\.)anthropic\.com$", re.I), "anthropic"),
    (re.compile(r"(?:^|\.)bigmodel\.cn$", re.I), "zhipu"),
    (re.compile(r"(?:^|\.)moonshot\.(?:cn|ai)$", re.I), "moonshot"),
    (re.compile(r"(?:^|\.)x\.ai$", re.I), "xai"),
    (re.compile(r"(?:^|\.)mistral\.ai$", re.I), "mistral"),
)

_LOGIN_VENDOR_PATTERNS = (
    (re.compile(r"codex|chatgpt|openai", re.I), "openai"),
    (re.compile(r"deepseek", re.I), "deepseek"),
    (re.compile(r"gemini|google", re.I), "google"),
    (re.compile(r"claude|anthropic", re.I), "anthropic"),
    (re.compile(r"grok|xai", re.I), "xai"),
)


def canonical_vendor(raw: str) -> str:
    """Return canonical lowercase vendor name, or '' when unknown or a generic harness."""
    key = re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())
    if not key or key in ("unknown", "opencode", "opencodego", "openrouter", "none", "auto"):
        return ""
    return _VENDOR_ALIASES.get(key, key)


def strip_harness_prefix(model: str) -> str:
    """Strip routing/harness prefixes such as `opencode-go/` to get the underlying model id."""
    return _HARNESS_PREFIX_RE.sub("", str(model or "").strip())


def vendor_from_model_id(model: str) -> str:
    """Derive canonical vendor directly from a resolved model id at runtime, or '' if unknown."""
    raw = str(model or "").strip()
    if not raw:
        return ""
    stripped = strip_harness_prefix(raw)
    for candidate in (stripped, raw):
        for rx, vendor in _MODEL_VENDOR_PATTERNS:
            if rx.search(candidate):
                return vendor
    # Explicit provider/model prefix when provider itself is a real vendor (e.g. openai/..., anthropic/...)
    if "/" in stripped:
        prefix = canonical_vendor(stripped.split("/", 1)[0])
        if prefix:
            return prefix
    return ""


def resolve_vendor(
    *,
    login: str = "",
    provider: str = "",
    model: str = "",
    api_url: str = "",
    explicit_vendor: str = "",
) -> str:
    """Deterministically resolve the AI model vendor, prioritizing runtime model id.

    Model rotation can change a role's vendor, so a recognized `model` id always takes
    precedence over static labels, hosts, or role names.
    """
    by_model = vendor_from_model_id(model)
    if by_model:
        return by_model
    v = canonical_vendor(explicit_vendor)
    if v:
        return v
    v = canonical_vendor(provider)
    if v:
        return v
    for rx, vendor in _LOGIN_VENDOR_PATTERNS:
        if login and rx.search(login):
            return vendor
    if api_url:
        host = (urllib.parse.urlparse(api_url).hostname or "").lower()
        for rx, vendor in _HOST_VENDOR_PATTERNS:
            if host and rx.search(host):
                return vendor
    return ""


def _opencode_chat_url(base_url: str) -> str:
    clean = str(base_url or DEFAULT_OPENCODE_GO_BASE_URL).strip().rstrip("/")
    if not clean:
        clean = DEFAULT_OPENCODE_GO_BASE_URL
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def build_diff_excerpt(pr_files: list[dict], *, redact_fn=None, budget: int = 12000) -> str:
    chunks: list[str] = []
    remaining = budget
    for f in (pr_files or [])[:20]:
        fname = str(f.get("filename") or "")
        status = str(f.get("status") or "modified")
        patch = str(f.get("patch") or "")
        if redact_fn is not None:
            patch = redact_fn(patch)
        entry = f"--- {fname} ({status}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})\n{patch[:1800]}"
        if len(entry) > remaining:
            entry = entry[:remaining]
        chunks.append(entry)
        remaining -= len(entry)
        if remaining <= 0:
            break
    return "\n".join(chunks).strip()


def _resp_header(resp, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "items"):
        return ""
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target and v is not None:
            return str(v).strip()
    return ""


def _parse_openai_compatible_response(resp, wire_model: str) -> tuple[str, str, str]:
    hdr_model = _resp_header(resp, "x-gateway-model")
    hdr_vendor = _resp_header(resp, "x-gateway-vendor")
    data = json.loads(resp.read().decode("utf-8", "replace"))
    text = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
    gw = data.get("gateway") if isinstance(data.get("gateway"), dict) else {}
    reported = str(gw.get("model") or "").strip() or hdr_model or str(data.get("model") or wire_model).strip()
    reported_vendor = str(gw.get("vendor") or "").strip() or hdr_vendor
    return text, reported, reported_vendor


def _call_model_http_with_meta(
    api_url: str,
    api_key: str,
    model: str,
    sys_prompt: str,
    user_prompt: str,
    timeout: float = 20.0,
    max_tokens: int = 400,
    response_format: dict | None = None,
) -> tuple[str, str, str]:
    """Call OpenAI-compatible (incl. AI gateway / OpenCode Go), Anthropic, or Gemini HTTP API.

    Returns `(response_text, reported_model_id, reported_vendor)`.
    """
    parsed = urllib.parse.urlparse(api_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("invalid reviewer API URL")
    host = (parsed.hostname or "").lower()

    if "generativelanguage.googleapis.com" in host and ":generateContent" in parsed.path:
        body = {
            "system_instruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key, "User-Agent": "agentops-autoland"}
        req = urllib.request.Request(api_url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8", "replace"))
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        reported = str(data.get("modelVersion") or model).strip()
        return text, reported, "google"

    if (host == "api.anthropic.com" or host.endswith(".anthropic.com")) and "/messages" in parsed.path:
        body = {
            "model": strip_harness_prefix(model),
            "system": sys_prompt,
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "agentops-autoland",
        }
        req = urllib.request.Request(api_url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8", "replace"))
        blocks = data.get("content") or []
        text = "".join(
            str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        reported = str(data.get("model") or model).strip()
        return text, reported, "anthropic"

    wire_model = strip_harness_prefix(model) if (host == "opencode.ai" or host.endswith(".opencode.ai")) else model
    body = {
        "model": wire_model,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if response_format is not None:
        body["response_format"] = response_format
    if wire_model.lower().startswith("deepseek") or host == "deepseek.com" or host.endswith(".deepseek.com"):
        body["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        api_url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "agentops-autoland",
        },
    )
    req.add_unredirected_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status}")
        return _parse_openai_compatible_response(resp, wire_model)


