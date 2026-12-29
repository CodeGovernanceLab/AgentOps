"""Signed requests to the webhook router, found through the Telegram bot it serves."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def router_url(token: str, path: str, agent: str) -> str | None:
    """Address of `path` on the router, "" when the bot has no webhook, None when it is not our router."""
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/getWebhookInfo", headers={"User-Agent": agent})
    with urllib.request.urlopen(req, timeout=10) as res:
        registered = json.load(res)["result"]["url"]
    if not registered:
        return ""
    url = urllib.parse.urlsplit(registered)
    if url.scheme != "https" or not url.hostname or url.path != "/telegram" or url.username or url.query:
        return None
    return url._replace(path=path).geturl()


def signed_post(token: str, endpoint: str, purpose: str, payload: dict, agent: str, timeout: int = 45) -> dict:
    """Send `payload` signed for one purpose. The token itself is never sent and redirects are not followed."""
    body = json.dumps({"ts": int(time.time()), **payload}, separators=(",", ":")).encode()
    signature = hmac.new(token.encode(), purpose.encode() + b"\n" + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(endpoint, data=body, headers={
        "Content-Type": "application/json", "X-AgentOps-Digest": "sha256=" + signature, "User-Agent": agent})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as res:
        return json.load(res)
