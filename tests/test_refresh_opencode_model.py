"""Offline tests for bin/agentops-refresh-opencode-model. No network, no credentials."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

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
        self.assertTrue(rm.is_upgrade("deepseek-v4.1-pro", "deepseek-v4.1-flash"))
        self.assertFalse(rm.is_upgrade("deepseek-v4.1-flash", "deepseek-v4.1-flash"))

    def test_main_outputs_json_report(self):
        catalog = [{"id": "deepseek-v4.1-flash", "go": {"monthly_usage": {"go": 100}}}]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = rm.main(["--current", "deepseek-v4.1-flash"], fetch_fn=lambda _url: catalog)
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["latest"], "deepseek-v4.1-flash")
        self.assertFalse(report["changed"])


if __name__ == "__main__":
    unittest.main()
