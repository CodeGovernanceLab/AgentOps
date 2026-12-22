"""Logs, summaries and issues of this repository are public."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gates.codeowners_change import analyze_codeowners_change
from gates.public_output import hidden_count, private_repositories, public_note, without_private

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_public", str(ROOT / "bin" / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class PublicOutputTests(unittest.TestCase):
    def test_only_a_repository_known_to_be_public_is_shown(self):
        private = private_repositories([
            {"repo": "acme/open", "private": False}, {"repo": "acme/closed", "private": True}, {"repo": "acme/unknown"}])
        items = [{"repo": "acme/open"}, {"repo": "acme/closed"}, {"repo": "acme/unknown"}]
        self.assertEqual(without_private(private, items), [[{"repo": "acme/open"}]])
        self.assertEqual(hidden_count(private, items), 2)
        self.assertEqual(public_note("text", 0), "text")
        self.assertIn("2 item(s) in private", public_note("", 2))

    def test_weekly_report_prints_no_private_title_but_telegram_gets_it(self):
        weekly = load("agentops-weekly-report")
        entry = {"number": 1, "url": "https://example.test/1", "merged_at": "2026-12-21T00:00:00Z", "tier": "GREEN",
                 "auto_approved": True, "review_vendors": [], "reasons": [], "ai_lane": ""}
        entries = [{**entry, "repo": "acme/open", "title": "Open title", "private": False},
                   {**entry, "repo": "acme/closed", "title": "Secret title", "private": True}]
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"AGENTOPS_OWNERS": "acme", "GITHUB_STEP_SUMMARY": str(summary), "TELEGRAM_BOT_TOKEN": "t",
                   "TELEGRAM_CHAT_ID": "1", "AGENTOPS_DRY_RUN": ""}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(weekly, "collect_weekly_entries", return_value=entries), \
                    mock.patch.object(weekly, "send_telegram", return_value=True) as telegram, contextlib.redirect_stdout(out):
                self.assertEqual(weekly.main(), 0)
            public = out.getvalue() + summary.read_text(encoding="utf-8")
        self.assertIn("Open title", public)
        self.assertIn("1 item(s) in private", public)
        self.assertNotIn("Secret title", public)
        self.assertNotIn("acme/closed", public)
        self.assertIn("Secret title", telegram.call_args.args[2])

    def test_daily_digest_runs_end_to_end_without_private_titles(self):
        digest = load("agentops-digest")
        repos = [{"full_name": "acme/open", "private": False, "owner": {"login": "acme"}},
                 {"full_name": "acme/closed", "private": True, "owner": {"login": "acme"}}]

        def pages(token, path, key=None):
            if path.startswith("/installation/repositories"):
                return repos
            if "/pulls?" in path:
                name = "Open title" if "acme/open" in path else "Secret title"
                return [{"number": 5, "title": name, "html_url": f"https://example.test{path}", "state": "open", "user": {"login": "x"},
                         "labels": [{"name": "needs-human"}], "head": {"sha": "b" * 40}, "updated_at": "2026-12-20T00:00:00Z",
                         "created_at": "2026-12-20T00:00:00Z"}]
            return []

        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"AGENTOPS_OWNERS": "acme", "GITHUB_STEP_SUMMARY": str(summary), "AGENTOPS_DRY_RUN": "1"}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(digest, "token_for", return_value="t"), \
                    mock.patch.object(digest, "gh_get_pages", side_effect=pages), contextlib.redirect_stdout(out):
                digest.main()
            public = out.getvalue() + summary.read_text(encoding="utf-8")
        self.assertIn("Open title", public)
        self.assertIn("1 item(s) in private", public)
        self.assertNotIn("Secret title", public)
        self.assertNotIn("acme/closed", public)

    def test_yellow_reaches_the_daily_digest_whatever_urgency_was_stored(self):
        digest = load("agentops-digest")
        sha = "a" * 40
        pull = {"repo": "acme/open", "number": 3, "state": "open", "head": {"sha": sha}, "labels": ["needs-human"], "title": "x"}
        state = ('<!-- agentops-state {"tier":"YELLOW","card_urgency":"immediate","escalated_head":"%s",'
                 '"escalated":"YELLOW cap reached"} -->\nx' % sha)
        comment = {"id": 1, "body": state, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}}
        items = digest.select_daily_red_digest_items(
            [pull], comments_fn=lambda repo, num: [comment], inspect_fn=lambda *a: ("ready", []),
            now=datetime(2026, 12, 22, tzinfo=timezone.utc))
        self.assertEqual([(i["number"], i["tier"]) for i in items], [(3, "YELLOW")])


class CodeownersTests(unittest.TestCase):
    def test_a_new_broad_rule_must_keep_the_owners_of_rules_above_it(self):
        base = "/src/special.py @owner\n"
        self.assertEqual(analyze_codeowners_change(base, base + "/src/\n")[0], "loosen")
        self.assertEqual(analyze_codeowners_change(base, base + "/src/ @other\n")[0], "loosen")
        self.assertEqual(analyze_codeowners_change(base, base + "/src/ @owner @other\n")[0], "tighten")
        self.assertEqual(analyze_codeowners_change(base, "/src/ @other\n" + base)[0], "tighten")

    def test_a_bare_file_name_still_covers_nested_files_after_one_was_deleted(self):
        for pattern, expected in (("special.py", "loosen"), ("/special.py", "tighten")):
            base = f"* @owner\n{pattern} @owner @sec\n"
            self.assertEqual(analyze_codeowners_change(base, "* @owner\n", removed_files={"special.py"})[0], expected, pattern)


if __name__ == "__main__":
    unittest.main()
