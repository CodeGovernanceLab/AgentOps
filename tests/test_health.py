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
                "repo": "QuantStrategyLab/QuantAdvisorResearch",
                "number": 166,
                "title": "feat: cleared 45m ago",
                "html_url": "https://github.com/QuantStrategyLab/QuantAdvisorResearch/pull/166",
                "state": "open",
                "draft": False,
                "labels": [{"name": "owner-approved"}],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T19:45:00Z",
            },
            {
                "repo": "Pigbibi/App",
                "number": 10,
                "title": "freshly cleared 10m ago",
                "state": "open",
                "draft": False,
                "labels": [],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T20:20:00Z",
            },
            {
                "repo": "Pigbibi/App",
                "number": 11,
                "title": "already needs-human",
                "state": "open",
                "draft": False,
                "labels": [{"name": "needs-human"}],
                "risk_gate_state": "success",
                "risk_gate_updated_at": "2026-12-05T18:00:00Z",
            },
            {
                "repo": "Pigbibi/App",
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

    def test_evaluate_health_detects_router_silence_and_formats_report(self):
        now = dt.datetime(2026, 12, 5, 20, 30, tzinfo=dt.timezone.utc)
        stale = [{
            "repo": "QuantStrategyLab/QuantAdvisorResearch",
            "number": 166,
            "title": "feat: cleared",
            "url": "https://github.com/QuantStrategyLab/QuantAdvisorResearch/pull/166",
            "cleared_at": "2026-12-05T19:54:31Z",
            "age_minutes": 35,
        }]
        res = health.evaluate_health(stale, last_dispatch_at="2026-12-05T17:32:07Z", now=now)
        self.assertFalse(res["healthy"])
        self.assertTrue(res["router_silent"])
        report = health.format_health_report(
            res,
            owner_login="Pigbibi",
            backfill_results=["`QuantStrategyLab/QuantAdvisorResearch#166` -> merged abc12345"],
        )
        self.assertIn("@Pigbibi", report)
        self.assertIn("QuantAdvisorResearch#166", report)
        self.assertIn("no repository_dispatch received", report)
        self.assertIn("Auto-Backfill Results", report)

        ok = health.evaluate_health([], last_dispatch_at="2026-12-05T20:10:00Z", now=now, open_eligible_count=2)
        self.assertTrue(ok["healthy"])
        self.assertFalse(ok["router_silent"])


if __name__ == "__main__":
    unittest.main()
