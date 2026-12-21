import datetime as dt
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("agentops_health", str(ROOT / "bin" / "agentops-health"))
spec = importlib.util.spec_from_loader(loader.name, loader)
health = importlib.util.module_from_spec(spec)
loader.exec_module(health)


class HealthCheckTests(unittest.TestCase):
    def test_prs_autoland_already_blocked_are_not_routing_failures(self):
        head = "a" * 40

        def state(status, blocked=head[:12], login="cgl-coordinator[bot]", kind="Bot"):
            body = f'<!-- agentops-state {{"history": [{{"head": "{blocked}", "fp": "x", "count": 1}}]}} -->\n**Autoland:** {status}'
            return [{"user": {"login": login, "type": kind}, "body": body}]

        blocked = state("`aaaaaaa` (Dependabot) is blocked:\n\n- pr-template")
        check = lambda comments, sha=head: health.blocked_by_autoland(comments, sha, "cgl-coordinator")
        self.assertTrue(check(blocked))
        self.assertTrue(check(state("`aaaaaaa` needs a fix by the author agent (`agent:needs-fix`):")))
        self.assertFalse(check(blocked, "b" * 40))  # new head: must be evaluated
        self.assertFalse(check(state("waiting: risk-gate")))  # blocker cleared on the same head
        self.assertFalse(check(state("`aaaaaaa` (Dependabot) is blocked:", login="mallory", kind="User")))
        self.assertFalse(check([]))

        items = [{"repo": "acme/app", "number": 1, "head_sha": head}, {"repo": "acme/app", "number": 2, "head_sha": head}]

        def request(token, method, path):
            if "/issues/2/" in path:
                raise OSError("network")
            return blocked

        kept = health.drop_blocked_prs(items, "cgl-coordinator", request_fn=request, token_fn=lambda owner: "t")
        self.assertEqual([i["number"] for i in kept], [2])  # an unreadable state is kept, never hidden

    def test_find_stale_cleared_prs_filters_threshold_and_labels(self):
        now = dt.datetime(2026, 12, 5, 20, 30, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "acme/example-service",
                "number": 166,
                "title": "feat: cleared 45m ago",
                "html_url": "https://github.com/acme/example-service/pull/166",
                "state": "open",
                "draft": False,
                "labels": [{"name": "owner-approved"}],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T19:45:00Z",
            },
            {
                "repo": "acme/app",
                "number": 10,
                "title": "freshly cleared 10m ago",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T20:20:00Z",
            },
            {
                "repo": "acme/app",
                "number": 11,
                "title": "already needs-human",
                "state": "open",
                "draft": False,
                "labels": [{"name": "needs-human"}],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T18:00:00Z",
            },
            {
                "repo": "acme/app",
                "number": 12,
                "title": "still pending risk-gate",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "pending",
                "risk_gate_updated_at": "2026-12-05T18:00:00Z",
            },
        ]
        stale = health.find_stale_cleared_prs(prs, now=now, stale_minutes=30)
        self.assertEqual([p["number"] for p in stale], [166])
        self.assertEqual(stale[0]["age_minutes"], 45)

    def test_evaluate_health_detects_router_silence_and_redacts_public_alert(self):
        now = dt.datetime(2026, 12, 5, 20, 30, tzinfo=dt.timezone.utc)
        stale = [{
            "repo": "acme/private-repo",
            "number": 166,
            "title": "feat: secret title",
            "url": "https://github.com/acme/private-repo/pull/166",
            "cleared_at": "2026-12-05T19:54:31Z",
            "age_minutes": 35,
        }]
        res = health.evaluate_health(stale, last_dispatch_at="2026-12-05T17:32:07Z", now=now)
        self.assertFalse(res["healthy"])
        self.assertTrue(res["router_silent"])
        detailed = health.format_health_report(
            res,
            owner_login="boss",
            backfill_results=["`acme/private-repo#166` -> merged abc12345"],
            include_pr_details=True,
        )
        self.assertIn("@boss", detailed)
        self.assertIn("acme/private-repo#166", detailed)
        self.assertIn("Auto-Backfill Results", detailed)

        public = health.format_health_report(
            res,
            owner_login="boss",
            backfill_results=["`acme/private-repo#166` -> merged abc12345"],
            include_pr_details=False,
        )
        self.assertIn("@boss", public)
        self.assertIn("1 cleared PR(s) exceeded 30m", public)
        self.assertNotIn("private-repo", public)
        self.assertNotIn("secret title", public)

        ok = health.evaluate_health([], last_dispatch_at="2026-12-05T20:10:00Z", now=now, open_eligible_count=2)
        self.assertTrue(ok["healthy"])
        self.assertFalse(ok["router_silent"])

    def test_inspect_autoland_runs_flags_startup_failure_and_ignores_failed_as_success(self):
        now = dt.datetime(2026, 12, 7, 20, 0, tzinfo=dt.timezone.utc)
        runs = [
            {
                "conclusion": "startup_failure",
                "display_title": "autoland-reconcile",
                "updated_at": "2026-12-07T19:27:24Z",
                "html_url": "https://github.com/acme/AgentOps/actions/runs/1",
            },
            {
                "conclusion": "success",
                "display_title": "autoland",
                "updated_at": "2026-12-07T19:04:55Z",
            },
        ]
        last_ok, failures = health.inspect_autoland_runs(runs, now=now, lookback_minutes=130)
        self.assertEqual(last_ok, "2026-12-07T19:04:55Z")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["conclusion"], "startup_failure")
        res = health.evaluate_health([], last_dispatch_at=last_ok, now=now, recent_failures=failures)
        self.assertFalse(res["healthy"])
        self.assertIn("startup_failure", res["reasons"][0])

    def test_find_stale_advisory_wait_prs_picks_up_r2_agent_approved_past_window(self):
        now = dt.datetime(2026, 12, 14, 13, 15, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "acme/service",
                "number": 48,
                "title": "feat: R2 waiting for advisory window expiry",
                "html_url": "https://github.com/acme/service/pull/48",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "failure",
                "risk_gate_description": "R2: needs owner-approved or agent-approved",
                "risk_gate_updated_at": "2026-12-14T12:23:00Z",
            },
            {
                "repo": "acme/service",
                "number": 49,
                "title": "feat: still inside 30m advisory window",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "failure",
                "risk_gate_description": "R2: needs owner-approved or agent-approved",
                "risk_gate_updated_at": "2026-12-14T13:05:00Z",
            },
            {
                "repo": "acme/service",
                "number": 50,
                "title": "feat: owner-only R3 must not be treated as advisory wait",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "failure",
                "risk_gate_description": "R2: needs owner-approved",
                "risk_gate_updated_at": "2026-12-14T12:00:00Z",
            },
            {
                "repo": "acme/service",
                "number": 51,
                "title": "feat: needs-human skipped",
                "state": "open",
                "draft": False,
                "labels": [{"name": "needs-human"}],
                "risk_gate_state": "failure",
                "risk_gate_description": "R2: needs owner-approved or agent-approved",
                "risk_gate_updated_at": "2026-12-14T12:00:00Z",
            },
        ]
        stale = health.find_stale_advisory_wait_prs(prs, now=now, stale_minutes=30)
        self.assertEqual([p["number"] for p in stale], [48])
        self.assertEqual(stale[0]["age_minutes"], 52)
        self.assertEqual(stale[0]["reason"], "advisory_wait_expired")

    def test_dispatch_autoland_backfill_uses_repository_dispatch(self):
        calls = []

        def fake_req(token, method, path, body=None):
            calls.append((token, method, path, body))
            return {}

        res = health.dispatch_autoland_backfill(
            "coord-tok", "CodeGovernanceLab/AgentOps", "acme/service", 48, request_fn=fake_req
        )
        self.assertEqual(res, "dispatched autoland")
        self.assertEqual(
            calls,
            [(
                "coord-tok",
                "POST",
                "/repos/CodeGovernanceLab/AgentOps/dispatches",
                {"event_type": "autoland", "client_payload": {"repo": "acme/service", "ref": "48"}},
            )],
        )
        with self.assertRaises(RuntimeError):
            health.dispatch_autoland_backfill("", "CodeGovernanceLab/AgentOps", "acme/service", 48, request_fn=fake_req)


if __name__ == "__main__":
    unittest.main()
