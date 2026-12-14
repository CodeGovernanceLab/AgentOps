import datetime as dt
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("agentops_digest", str(ROOT / "bin" / "agentops-digest"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
digest = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(digest)


class DigestTests(unittest.TestCase):
    def test_classify_and_format_exceptions(self):
        now = dt.datetime(2026, 12, 5, 1, 0, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "Org/RepoA",
                "number": 10,
                "state": "open",
                "draft": False,
                "title": "Deploy worker change",
                "html_url": "https://github.com/Org/RepoA/pull/10",
                "labels": [{"name": "needs-human"}],
                "updated_at": "2026-12-05T00:30:00Z",
            },
            {
                "repo": "Org/RepoB",
                "number": 20,
                "state": "open",
                "draft": False,
                "title": "Stuck refactor",
                "html_url": "https://github.com/Org/RepoB/pull/20",
                "labels": [{"name": "agent:needs-fix"}],
                "updated_at": "2026-12-03T12:00:00Z",
            },
            {
                "repo": "Org/RepoC",
                "number": 30,
                "state": "open",
                "draft": False,
                "title": "Fresh PR",
                "html_url": "https://github.com/Org/RepoC/pull/30",
                "labels": [],
                "updated_at": "2026-12-04T20:00:00Z",
            },
            {
                "repo": "Org/RepoD",
                "number": 40,
                "state": "open",
                "draft": True,
                "title": "Old draft ignored",
                "html_url": "https://github.com/Org/RepoD/pull/40",
                "labels": [],
                "updated_at": "2026-12-01T00:00:00Z",
            },
        ]
        needs_human, stalled = digest.classify_prs(prs, now=now, stalled_hours=24)
        self.assertEqual([p["number"] for p in needs_human], [10])
        self.assertEqual([p["number"] for p in stalled], [20])
        md = digest.format_digest(needs_human, stalled, stalled_hours=24)
        self.assertIn("Needs Human (1)", md)
        self.assertIn("Stalled >24h (1)", md)
        self.assertIn("Org/RepoA#10", md)
        self.assertIn("Org/RepoB#20", md)
        self.assertNotIn("Org/RepoC#30", md)

    def test_empty_digest_is_silent(self):
        self.assertEqual(digest.format_digest([], []), "")

    def test_daily_red_digest_batches_matching_heads_and_drops_changed_heads(self):
        sha_a = "a" * 40
        sha_b = "b" * 40
        sha_b_new = "c" * 40
        sha_u = "d" * 40
        prs = [
            {
                "repo": "Org/RepoA", "number": 10, "state": "open", "draft": False,
                "title": "Non-urgent governance config",
                "html_url": "https://github.com/Org/RepoA/pull/10",
                "labels": [{"name": "needs-human"}],
                "head": {"sha": sha_a},
            },
            {
                # Head changed after escalation -> MUST be dropped from batch!
                "repo": "Org/RepoB", "number": 20, "state": "open", "draft": False,
                "title": "Changed head PR",
                "html_url": "https://github.com/Org/RepoB/pull/20",
                "labels": [{"name": "needs-human"}],
                "head": {"sha": sha_b_new},
            },
            {
                # Immediate/urgent RED -> not batched into daily digest.
                "repo": "Org/RepoC", "number": 30, "state": "open", "draft": False,
                "title": "Production deploy",
                "html_url": "https://github.com/Org/RepoC/pull/30",
                "labels": [{"name": "needs-human"}],
                "head": {"sha": sha_u},
            },
        ]
        comments_by_pr = {
            ("Org/RepoA", 10): [
                {
                    "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                    "body": f'<!-- agentops-state {{"card_urgency":"daily_digest","escalated_head":"{sha_a}","escalated":"changes governance code","escalated_can_approve":true}} -->\nstatus',
                },
                # Forged non-coordinator comment attempting to override must be ignored.
                {
                    "user": {"login": "attacker", "type": "User"},
                    "body": f'<!-- agentops-state {{"card_urgency":"immediate","escalated_head":"{sha_a}"}} -->',
                },
            ],
            ("Org/RepoB", 20): [
                {
                    "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                    "body": f'<!-- agentops-state {{"card_urgency":"daily_digest","escalated_head":"{sha_b}","escalated":"changes owner path"}} -->\nstatus',
                },
            ],
            ("Org/RepoC", 30): [
                {
                    "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                    "body": f'<!-- agentops-state {{"card_urgency":"immediate","escalated_head":"{sha_u}","escalated":"production deploy"}} -->\nstatus',
                },
            ],
        }
        items = digest.select_daily_red_digest_items(
            prs,
            comments_fn=lambda r, n: comments_by_pr.get((r, n), []),
            coordinator_login="cgl-agent-coordinator",
        )
        self.assertEqual([(i["repo"], i["number"]) for i in items], [("Org/RepoA", 10)])
        text, markup = digest.build_daily_red_digest_telegram(
            items, secret="sec-test", locale="zh", now_sec=1_700_000_000,
        )
        self.assertIn("[1] Org/RepoA#10 [head:aaaaaaaaaaaa]", text)
        self.assertIn("https://github.com/Org/RepoA/pull/10", text)
        self.assertIsNotNone(markup)
        row = markup["inline_keyboard"][0]
        self.assertEqual(len(row), 2)
        self.assertTrue(row[0]["callback_data"].startswith("d1:a:1:"))
        self.assertTrue(row[1]["callback_data"].startswith("d1:h:1:"))
        self.assertLessEqual(len(row[0]["callback_data"]), 64)

    def test_oversized_digest_chunks_without_orphaning_button_targets(self):
        many = [
            {
                "repo": f"Org/VeryLongRepositoryName{i:02d}",
                "number": 100 + i,
                "title": f"Governance config update #{i}",
                "url": f"https://github.com/Org/VeryLongRepositoryName{i:02d}/pull/{100 + i}",
                "head_sha": f"{i:040x}",
                "reason": "changes governance code/path `.github/governance/rules.json` requiring non-urgent owner review",
                "can_approve": True,
            }
            for i in range(1, 31)
        ]
        msgs = digest.build_daily_red_digest_messages(many, secret="sec-test", locale="en", now_sec=1_700_000_000)
        self.assertGreater(len(msgs), 1, "30-item digest must split across multiple messages")
        total_rows = 0
        for text, markup in msgs:
            self.assertLessEqual(len(text), 3900)
            rows = markup["inline_keyboard"]
            total_rows += len(rows)
            for idx, row in enumerate(rows, 1):
                self.assertIn(f"[{idx}] ", text)
                self.assertTrue(row[0]["callback_data"].startswith(f"d1:a:{idx}:"))
        self.assertEqual(total_rows, 30)


if __name__ == "__main__":
    unittest.main()
