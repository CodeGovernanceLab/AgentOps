"""One read-only chat call to the central AI gateway."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

# A thinking reviewer, then its fallback, both have to fit.
REVIEW_TIMEOUT_SECONDS = 75.0


def call_gateway_review(
    url: str, token: str, sys_prompt: str, user_prompt: str, *,
    timeout: float, temperature: float = 0.0, max_tokens: int = 400, scenario: str = "review",
) -> tuple[str, dict]:
    """Return review content and hop identity from the same gateway response."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("invalid gateway URL")
    body = {
        "model": scenario, "stream": False, "temperature": temperature,
        "max_tokens": max_tokens, "thinking": {"type": "disabled"},
        "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
    }
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "agentops-autoland"},
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        response = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as err:
        err.close()  # ResourceWarning would otherwise include the server's reason phrase.
        raise
    with response as resp:
        if not 200 <= resp.status < 300 or hasattr(req, "redirect_dict") or getattr(resp, "url", url) != url:
            raise RuntimeError("gateway request failed")
        headers = {}
        for name, value in getattr(resp, "headers", {}).items():
            key = name.lower()
            if key in ("x-gateway-vendor", "x-gateway-model"):
                if key in headers or "," in value:
                    raise ValueError("ambiguous gateway headers")
                headers[key] = value.strip()
        data = json.loads(resp.read().decode("utf-8", "replace"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
    return content if isinstance(content, str) else "", headers


def brief_scenario(pull_request: dict | None) -> str:
    """Pick the scenario for a plain-language brief.

    `brief` may use DeepSeek, which must not receive private code (Owner decision,
    2026-12-22). Anything not known to be public counts as private.
    """
    repo = ((pull_request or {}).get("base") or {}).get("repo") or {}
    return "brief" if repo.get("private") is False else "cheap_text"
