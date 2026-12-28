"""Tell AI-supply failures (quota, gateway outage) apart from a runner that really failed."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

GATEWAY_SCENARIO = "coding_agent"
QUOTA_REASON = "quota used up"
# A finished tool call, as in every agent turn after the first. A vendor may accept a
# plain prompt yet reject replayed tool calls, which would fail each run midway.
PROBE_CONVERSATION = {
    "messages": [
        {"role": "user", "content": "Run the tool once, then reply with OK."},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_probe", "type": "function", "function": {"name": "probe", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_probe", "content": "done"},
    ],
    "tools": [{"type": "function", "function": {
        "name": "probe", "description": "Health probe", "parameters": {"type": "object", "properties": {}}}}],
}
UPSTREAM_UNAVAILABLE_RE = re.compile(r"\bupstream_(?:unavailable|rate_limited)\b")
QUOTA_EXHAUSTED_RE = re.compile(
    r"(?:"
    r"\b429\b[^\n]*(?:rate[ -]?limit|too many requests|quota|credit|balance)"
    r"|(?:rate[ -]?limit|too many requests)[^\n]*\b429\b"
    r"|\b(?:quota|credit|credits|balance|usage limit|spending limit|monthly limit|daily limit)\s+(?:exceeded|exhausted|depleted|reached)\b"
    r"|\b(?:insufficient|out of|no remaining)\s+(?:quota|credit|credits|balance|funds)\b"
    r"|\b(?:exceeded your current quota|rate_limit_exceeded|insufficient_quota|quota_exceeded|billing hard limit)\b"
    r")",
    re.I,
)


def is_quota_exhausted(stderr: str, stdout: str = "") -> bool:
    """Return True when runner output indicates quota/credit/rate-limit exhaustion."""
    return any(QUOTA_EXHAUSTED_RE.search(stream[-4000:]) for stream in (stderr or "", stdout or "") if stream)


def is_upstream_unavailable(stderr: str, stdout: str = "") -> bool:
    """Return True when the runner failed because the AI gateway had no usable vendor."""
    return any(UPSTREAM_UNAVAILABLE_RE.search(stream[-4000:]) for stream in (stderr or "", stdout or "") if stream)


def _quota_used_up(err) -> bool:
    """True when every vendor refused for quota; an outage or a rejected request is not that."""
    try:
        error = json.loads(err.read(16384))["error"]
        reasons = {attempt.get("reason") for attempt in error.get("attempts") or []}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    return reasons == {"quota"}


def gateway_unavailable_reason(env=None, opener=urllib.request.urlopen) -> str:
    """Probe the coding scenario with one tool-using turn; return "" when usable or when no gateway is configured.

    Runs before any claim, so an exhausted subscription or a vendor outage never
    spends a pull request's per-head attempts. The worker resumes by itself once
    the gateway answers again.
    """
    env = os.environ if env is None else env
    base = (env.get("AI_GATEWAY_URL") or "").strip().rstrip("/")
    token = (env.get("AI_GATEWAY_TOKEN") or "").strip()
    if not base:
        return ""
    if not token:
        return "missing AI_GATEWAY_TOKEN"
    body = {"model": GATEWAY_SCENARIO, "stream": True, "max_tokens": 16, **PROBE_CONVERSATION}
    req = urllib.request.Request(
        f"{base}/v1/chat/completions", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "agentops-fix-worker"},
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with opener(req, timeout=90) as resp:
            resp.read()
        return ""
    except urllib.error.HTTPError as err:
        with err:
            return QUOTA_REASON if _quota_used_up(err) else f"HTTP {err.code}"
    except (OSError, ValueError) as err:
        return type(err).__name__


def classify_runner_failure(res) -> tuple[str, str, str]:
    """Return (outcome, summary, last output line); outcome is "error" unless the AI supply ran out."""
    stderr, stdout = res.stderr or "", res.stdout or ""
    tail = ((stderr or stdout).strip().splitlines() or [""])[-1][:200]
    if is_quota_exhausted(stderr, stdout):
        return "quota_exhausted", "skipped (runner quota exhausted; no fallback)", tail
    if is_upstream_unavailable(stderr, stdout):
        return "upstream_unavailable", "skipped (AI gateway unavailable; claim released)", tail
    return "error", f"runner exited {res.returncode}", tail


def paused_notice(env=None) -> tuple[str, bool]:
    """Return (message, needs_attention); the message is "" when work can start.

    Autofix is optional and has no paid fallback, so a used-up subscription is an
    expected pause that ends by itself. Anything else may need a repair.
    """
    reason = gateway_unavailable_reason(env)
    if not reason:
        return "", False
    level = "notice" if reason == QUOTA_REASON else "warning"
    return (f"::{level}::Builder autofix paused: AI gateway `{GATEWAY_SCENARIO}` unavailable ({reason}); "
            "no pull request claimed."), reason != QUOTA_REASON
