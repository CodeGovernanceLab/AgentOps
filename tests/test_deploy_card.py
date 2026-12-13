"""Offline deployment card tests."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("deploy_card", str(ROOT / "bin/agentops-deploy-card"))
card = importlib.util.module_from_spec(importlib.util.spec_from_loader("deploy_card", loader))
loader.exec_module(card)


def pr(number, *labels, branch="stable"):
    return {"number": number, "title": f"改动 {number}", "html_url": f"https://github.com/o/r/pull/{number}",
            "labels": [{"name": label} for label in labels], "merged_at": "2026-01-01T00:00:00Z",
            "base": {"ref": branch, "repo": {"full_name": "o/r"}}}


class DeployCardTest(unittest.TestCase):
    @patch.object(card, "gh")
    def test_preview(self, gh):
        one = pr(1, "risk:R2", "owner-approved")
        gh.side_effect = [
            {"default_branch": "stable"}, [{"headSha": "base"}], {"commit": {"sha": "tip"}},
            [{"status": "ahead", "total_commits": 2, "commits": [{"sha": "a"}]}, {"commits": [{"sha": "b"}]}],
            [[one, pr(4, branch="other")], [dict(pr(5), merged_at=None)]],
            [[one, pr(2, "R1", "agent-approved"), pr(3, "docs")]],
        ]
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(card.runpy, "run_path") as sender:
            self.assertEqual(card.main(["o/r", "Deploy app"]), 0)
        sender.assert_not_called()
        gh.assert_any_call("run", "list", "--repo", "o/r", "--workflow", "Deploy app", "--branch", "stable",
                           "--status", "success", "--limit", "1", "--json", "headSha")
        gh.assert_any_call("api", "repos/o/r/compare/base...tip?per_page=100", "--paginate", "--slurp")
        text = out.getvalue()
        self.assertIn("共合并 3 个 PR", text)
        self.assertEqual(text.count("#1 改动 1"), 1)
        self.assertIn("risk:R2 · 放行：owner-approved", text)
        self.assertIn("R1 · 放行：agent-approved", text)
        self.assertIn("未标注 · 放行：其他", text)
        self.assertIn("https://github.com/o/r/pull/3", text)
        self.assertNotIn("#4", text)
        self.assertNotIn("#5", text)

    @patch.object(card, "gh", side_effect=[{"default_branch": "main"}, []])
    def test_no_success(self, gh):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(card.main(["o/r", "deploy.yml"]), 1)
        self.assertIn("无法确定上次部署", err.getvalue())

    @patch.object(card, "gh", return_value=[{"status": "diverged"}])
    def test_unrelated_history(self, gh):
        with self.assertRaisesRegex(RuntimeError, "无法确定上次部署"):
            card.merged_prs("o/r", "main", "a", "b")

    @patch.object(card, "deployment_range", return_value=("main", "a", "b"))
    @patch.object(card, "merged_prs", return_value=[dict(pr(i), title="改" * 200) for i in range(30)])
    def test_split_messages(self, merged, deployment):
        messages = list(card.cards("o/r", "Deploy"))
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(m) <= 4096 and m.startswith("部署风险卡") for m in messages))
        self.assertEqual("".join(messages).count("https://github.com/"), 30)

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "<token>", "TELEGRAM_CHAT_ID": "<chat>"})
    @patch.object(card, "deployment_range", return_value=("main", "a", "a"))
    @patch("urllib.request.urlopen")
    def test_send(self, urlopen, deployment):
        urlopen.return_value.__enter__.return_value.status = 200
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(card.main(["o/r", "Deploy", "--send"]), 0)
        self.assertIn("共合并 0 个 PR", out.getvalue())
        urlopen.assert_called_once()
