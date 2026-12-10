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

    def test_send_telegram_alert_and_sync_alert_issue_transitions(self):
        # Unconfigured skips cleanly.
        self.assertFalse(health.send_telegram_alert("", "", "hello"))
        sent = []
        self.assertTrue(health.send_telegram_alert("tok", "123", "alert", send_fn=lambda t: (sent.append(t), True)[1]))
        self.assertEqual(sent, ["alert"])
        # Fail-open on transport exception.
        self.assertFalse(health.send_telegram_alert("tok", "123", "alert", send_fn=lambda _t: (_ for _ in ()).throw(OSError("boom"))))

        orig_req = health.gh_request
        try:
            # No existing open alert + unhealthy -> opened
            health.gh_request = lambda tok, method, path, body=None: [] if method == "GET" else {"number": 1}
            self.assertEqual(health.sync_alert_issue("tok", "acme/AgentOps", False, "bad"), "opened")
            # Existing open alert + unhealthy -> updated (no repeat Telegram spam)
            health.gh_request = lambda tok, method, path, body=None: [{"number": 1, "title": health.ALERT_TITLE}] if method == "GET" else {}
            self.assertEqual(health.sync_alert_issue("tok", "acme/AgentOps", False, "still bad"), "updated")
            # Existing open alert + healthy -> closed
            self.assertEqual(health.sync_alert_issue("tok", "acme/AgentOps", True, "ok"), "closed")
            self.assertEqual(health.sync_alert_issue("", "acme/AgentOps", False, "bad"), "noop")
        finally:
            health.gh_request = orig_req

    def test_main_dispatches_telegram_only_on_opened_and_closed(self):
        import os
        from unittest import mock

        tg_messages = []
        env = {
            "AGENTOPS_OWNERS": "acme",
            "AGENTOPS_AUTHORS": "cgl-agent-builder[bot]",
            "AGENTOPS_OWNER_LOGIN": "owner",
            "GITHUB_REPOSITORY": "acme/AgentOps",
            "GITHUB_TOKEN": "tok",
            "AGENTOPS_AUTO_BACKFILL": "false",
            "TELEGRAM_BOT_TOKEN": "tg-tok",
            "TELEGRAM_CHAT_ID": "12345",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(health, "list_candidate_prs", return_value=[]),
            mock.patch.object(health, "last_repository_dispatch_at", return_value=(None, [{"conclusion": "startup_failure", "display_title": "autoland"}])),
            mock.patch.object(health, "send_telegram_alert", side_effect=lambda t, c, msg: (tg_messages.append(msg), True)[1]),
        ):
            with mock.patch.object(health, "sync_alert_issue", return_value="opened"):
                self.assertEqual(health.main(), 0)
            with mock.patch.object(health, "sync_alert_issue", return_value="updated"):
                self.assertEqual(health.main(), 0)
            with mock.patch.object(health, "sync_alert_issue", return_value="closed"):
                self.assertEqual(health.main(), 0)
        self.assertEqual(len(tg_messages), 2)
        self.assertIn("runfailed / health alert", tg_messages[0])
        self.assertIn("recovered", tg_messages[1])


if __name__ == "__main__":
    unittest.main()
