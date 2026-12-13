import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path

from gates.dependabot_guard import find_dependabot_rebase_rejection

ROOT = Path(__file__).resolve().parent.parent
SWEEP_PATH = ROOT / "bin/agentops-entropy-sweep"
_SPEC = importlib.util.spec_from_loader(
    "agentops_entropy_sweep",
    importlib.machinery.SourceFileLoader("agentops_entropy_sweep", str(SWEEP_PATH)),
)
sweep = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sweep)


class DependabotGuardTests(unittest.TestCase):
    def test_detects_dependabot_push_access_rejection(self):
        comments = [
            {"user": {"login": "agentops-coordinator[bot]"}, "body": "@dependabot rebase", "created_at": "2026-12-13T01:00:00Z"},
            {"user": {"login": "dependabot[bot]"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T01:00:05Z"},
        ]
        reason = find_dependabot_rebase_rejection(comments)
        self.assertIn("only users with push access", reason)

    def test_ignores_non_dependabot_comments_and_respects_since(self):
        comments = [
            {"user": {"login": "random-user"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T02:00:00Z"},
            {"user": {"login": "dependabot[bot]"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T01:00:00Z"},
        ]
        self.assertEqual(find_dependabot_rebase_rejection(comments, since="2026-12-13T01:30:00Z"), "")


class EntropySweepTests(unittest.TestCase):
    def test_scan_detects_oversized_files_hot_functions_and_vendored_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "governance").mkdir()
            (root / "governance/merge_gate.py").write_text("# vendored\n", encoding="utf-8")
            (root / "src/big.py").write_text(
                "def long_fn(x):\n" + "    x += 1\n" * 15 + "    return x\n",
                encoding="utf-8",
            )
            (root / "bin").mkdir()
            (root / "bin/tool").write_text(
                "#!/usr/bin/env python3\ndef cli_fn(x):\n" + "    x += 1\n" * 12 + "    return x\n",
                encoding="utf-8",
            )
            report = sweep.scan_repository(root, max_lines=10, max_complexity=5, max_function_lines=10)
            self.assertTrue(report["has_vendored_gate"])
            self.assertIn((17, "src/big.py"), report["oversized_files"])
            self.assertEqual(len(report["hot_functions"]), 2)
            md = sweep.format_markdown(report)
            self.assertIn("src/big.py", md)
            self.assertIn("bin/tool:cli_fn", md)


if __name__ == "__main__":
    unittest.main()
