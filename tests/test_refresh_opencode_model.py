"""Offline tests for bin/agentops-refresh-opencode-model. No network, no credentials."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_loader = importlib.machinery.SourceFileLoader("refresh_model", str(ROOT / "bin/agentops-refresh-opencode-model"))
_spec = importlib.util.spec_from_loader("refresh_model", _loader)
rm = importlib.util.module_from_spec(_spec)
_loader.exec_module(rm)


class RefreshOpenCodeModelTests(unittest.TestCase):
    def test_selects_eligible_high_allowance_deepseek_and_skips_low_pool(self):
        catalog = [
            {"id": "deepseek-v4.1-flash", "go": {"monthly_usage": {"go": 100}}},
            {"id": "deepseek-v4-pro", "go": {"monthly_usage": {"go": 15}}},
            {"id": "glm-5.3", "go": {"monthly_usage": {"go": 200}}},
        ]
        model, usage = rm.select_best_deepseek_model(catalog)
        self.assertEqual(model, "deepseek-v4.1-flash")
        self.assertEqual(usage, 100.0)

    def test_prefers_pro_over_flash_at_same_version_once_pool_qualifies(self):
        catalog = [
            {"id": "deepseek-v4.1-flash", "go": {"monthly_usage": {"go": 100}}},
            {"id": "deepseek-v4.1-pro", "go": {"monthly_usage": {"go": 60}}},
        ]
        model, usage = rm.select_best_deepseek_model(catalog)
        self.assertEqual(model, "deepseek-v4.1-pro")
        self.assertEqual(usage, 60.0)
        self.assertTrue(rm.is_upgrade("deepseek-v4.1-pro", "deepseek-v4.1-flash", "builder"))
        self.assertFalse(rm.is_upgrade("deepseek-v4.1-flash", "deepseek-v4.1-flash", "builder"))

    def test_unified_all_roles_report_covers_review_builder_and_service(self):
        catalog = [
            {"id": "glm-5.3", "go": {"monthly_usage": {"go": 200}}},
            {"id": "glm-5.4", "go": {"monthly_usage": {"go": 15}}},
            {"id": "kimi-k3.1-pro", "go": {"monthly_usage": {"go": 60}}},
            {"id": "deepseek-v4.1-flash", "go": {"monthly_usage": {"go": 100}}},
            {"id": "deepseek-v4-pro", "go": {"monthly_usage": {"go": 15}}},
        ]
        env = {
            "OPENCODE_MODEL": "deepseek-v4.1-flash",
            "OPENCODE_REVIEW_MODEL": "glm-5.2",
            "OPENCODE_CROSS_REVIEW_MODEL": "kimi-k3.1-pro",
            "OPENCODE_SERVICE_MODEL": "glm-5.3",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(buf):
            rc = rm.main(["--role", "all"], fetch_fn=lambda _url: catalog)
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["changed"])
        self.assertEqual(report["roles"]["builder"]["latest"], "deepseek-v4.1-flash")
        self.assertFalse(report["roles"]["builder"]["changed"])
        self.assertEqual(report["roles"]["review_primary"]["latest"], "glm-5.3")
        self.assertTrue(report["roles"]["review_primary"]["changed"])
        self.assertEqual(report["roles"]["review_cross"]["latest"], "kimi-k3.1-pro")
        self.assertFalse(report["roles"]["review_cross"]["changed"])
        self.assertEqual(report["roles"]["service"]["latest"], "glm-5.3")
        self.assertFalse(report["roles"]["service"]["changed"])


if __name__ == "__main__":
    unittest.main()
