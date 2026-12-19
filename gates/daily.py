"""Read-only daily approval selection using Autoland's own CI and Owner evidence."""
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Load the extensionless entry point the same way as agentops-tasks.
_autoland = Path(__file__).resolve().parents[1] / "bin/agentops-autoland"
_loader = importlib.machinery.SourceFileLoader("autoland", str(_autoland))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
al = importlib.util.module_from_spec(_spec)
_loader.exec_module(al)


def _read_rules(gh, path, expected):
    status, data = gh.call("GET", path)
    if status in (403, 404):
        return expected()
    if status != 200 or not isinstance(data, expected):
        raise ValueError("branch rules unavailable")
    return data


def _contexts(entries):
    return {str(entry["context"]).strip() for entry in entries if isinstance(entry, dict) and entry.get("context")}


def _branch_checks(gh, repo, branch):
    """Daily delivery needs both sources and must defer on transient API errors."""
    ref = urllib.parse.quote(branch, safe="")
    rules = _read_rules(gh, f"/repos/{repo}/rules/branches/{ref}", list)
    protection = _read_rules(gh, f"/repos/{repo}/branches/{ref}/protection/required_status_checks", dict)
    names = {name.strip() for name in protection.get("contexts") or [] if isinstance(name, str)}
    names.update(_contexts(protection.get("checks") or []))
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
            names.update(_contexts((rule.get("parameters") or {}).get("required_status_checks") or []))
    return names


class DailyChecks(al.Coordinator):
    def _daily_required(self, gh, repo, branch, state):
        policy = self.policy(gh, repo, branch)
        # Populate the branch cache only after both requests succeed. Autoland
        # normally stops after finding rulesets and tolerates transient errors.
        key = (repo.lower(), branch)
        if key not in self._required_checks_cache:
            self._required_checks_cache[key] = sorted(_branch_checks(gh, repo, branch))
        required = self.required_checks(gh, repo, branch, policy)
        # The scheduled job may not have the Coordinator's private policy overrides.
        return sorted(set(required).union(state.get("required_checks") or []))

    def inspect(self, pr, state, labels):
        repo = pr["repo"]
        sha = pr["head"]["sha"]
        branch = pr["base"]["ref"]
        gh = self.api(repo.split("/")[0])
        runs, statuses = self.checks(gh, repo, sha)
        if self.is_owner_approved(gh, repo, pr["number"], sha, labels, statuses, st=state, pr=pr):
            return "approved", []
        required = self._daily_required(gh, repo, branch, state)
        ci = self.evaluate_ci_state(runs, statuses, required)
        if ci["pending"] or len(runs) >= 1000:
            return "waiting_on_ci", []
        for run in ci["latest_runs"]:
            if not al.is_approval_gate_run(run) and run.get("conclusion") not in al.PASSING_CONCLUSIONS:
                return "waiting_on_ci", []
        for name, status in statuses.items():
            if not al.is_approval_gate_status(name, status) and status.get("state") != "success":
                return "waiting_on_ci", []
        return "ready", ci["required_non_gate"]


def live_checks(tokens, cfg):
    checks = DailyChecks(cfg, token_fn=lambda _, org: tokens[org.lower()], client=al.GitHub, dry=True)

    def inspect(pr, st, labels):
        try:
            return checks.inspect(pr, st, labels)
        except (al.ApiError, OSError, ValueError, KeyError, TypeError):
            print(f"warning: incomplete evidence for {pr['repo']}#{pr['number']}", file=sys.stderr)
            return "unknown", []

    return inspect


def deliver_cards(token, chat_id, items):
    """Use the bot's registered interactive router. Never forward a credential or follow redirects."""
    if not items:
        return []
    ua = {"User-Agent": "agentops-digest/1.0"}
    try:
        info_req = urllib.request.Request(f"https://api.telegram.org/bot{token}/getWebhookInfo", headers=ua)
        with urllib.request.urlopen(info_req, timeout=10) as res:
            url = urllib.parse.urlsplit(json.load(res)["result"]["url"])
        if url.scheme != "https" or not url.hostname or url.path != "/telegram" or url.username or url.query:
            print("warning: daily interactive router webhook path unavailable; falling back to links", file=sys.stderr)
            return items
        endpoint = url._replace(path="/daily").geturl()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        code = getattr(exc, "code", "")
        print(f"warning: daily card router lookup failed ({type(exc).__name__} {code})".strip(), file=sys.stderr)
        return items

    items = sorted(items, key=lambda i: bool(i.get("stale") or i.get("deploy")))
    remaining = []
    for offset in range(0, len(items), 8):
        group = items[offset:offset + 8]
        payload = {"ts": int(time.time()), "chat": chat_id, "items": group}
        body = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(token.encode(), b"agentops-daily\n" + body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(endpoint, data=body, headers={
            "Content-Type": "application/json",
            "X-AgentOps-Digest": "sha256=" + signature,
            **ua,
        })
        try:
            with urllib.request.build_opener(al._NoRedirect).open(req, timeout=45) as res:
                handled = json.load(res)["handled"]
            unhandled = [it for i, it in enumerate(group) if i not in handled]
            if unhandled:
                print(
                    f"warning: daily router left {len(unhandled)}/{len(group)} card(s) unhandled; falling back to links",
                    file=sys.stderr,
                )
            remaining.extend(unhandled)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            code = getattr(exc, "code", "")
            print(f"warning: daily card delivery failed ({type(exc).__name__} {code})".strip(), file=sys.stderr)
            remaining.extend(group)
    return remaining
