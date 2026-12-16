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
            inspect_fn=lambda *_: ("ready", []),
            comments_fn=lambda r, n: comments_by_pr.get((r, n), []),
            coordinator_login="cgl-agent-coordinator",
        )
        self.assertEqual([(i["repo"], i["number"]) for i in items], [("Org/RepoA", 10)])
        msgs = digest.build_daily_red_digest_messages(items, locale="zh")
        self.assertEqual(len(msgs), 1)
        text = msgs[0]
        self.assertIsInstance(text, str)
        self.assertIn("[1] Org/RepoA#10 [head:aaaaaaaaaaaa]", text)
        self.assertIn("https://github.com/Org/RepoA/pull/10", text)

    def test_oversized_digest_chunks_plain_text_under_limit(self):
        many = [
            {
                "repo": f"Org/VeryLongRepositoryName{i:02d}",
                "number": 100 + i,
                "title": f"Governance config update #{i}",
                "url": f"https://github.com/Org/VeryLongRepositoryName{i:02d}/pull/{100 + i}",
                "head_sha": f"{i:040x}",
                "reason": "changes governance code/path `.github/governance/rules.json` requiring non-urgent owner review",
            }
            for i in range(1, 31)
        ]
        msgs = digest.build_daily_red_digest_messages(many, locale="en")
        self.assertGreater(len(msgs), 1, "30-item digest must split across multiple messages")
        total_items = 0
        for text in msgs:
            self.assertLessEqual(len(text), 3800)
            total_items += text.count("https://github.com/")
        self.assertEqual(total_items, 30)

    def test_daily_digest_includes_escalated_yellow_items_and_drops_changed_head(self):
        sha_y = "e" * 40
        sha_stale = "f" * 40
        prs = [
            {
                "repo": "Org/RepoY", "number": 41, "state": "open", "draft": False,
                "title": "Tighten policy rule",
                "html_url": "https://github.com/Org/RepoY/pull/41",
                "labels": [{"name": "needs-human"}],
                "head": {"sha": sha_y},
            },
            {
                "repo": "Org/RepoY", "number": 42, "state": "open", "draft": False,
                "title": "Stale YELLOW head",
                "html_url": "https://github.com/Org/RepoY/pull/42",
                "labels": [{"name": "needs-human"}],
                "head": {"sha": sha_stale},
            },
        ]
        comments_by_pr = {
            ("Org/RepoY", 41): [{
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": f'<!-- agentops-state {{"tier":"YELLOW","yellow_escalated":true,"escalated_head":"{sha_y}","escalated":"YELLOW AI reviewers disagreed"}} -->\nstatus',
            }],
            ("Org/RepoY", 42): [{
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": f'<!-- agentops-state {{"tier":"YELLOW","yellow_escalated":true,"escalated_head":"{sha_y}","escalated":"YELLOW cap reached"}} -->\nstatus',
            }],
        }
        items = digest.select_daily_red_digest_items(
            prs,
            inspect_fn=lambda *_: ("ready", []),
            comments_fn=lambda r, n: comments_by_pr.get((r, n), []),
            coordinator_login="cgl-agent-coordinator",
        )
        self.assertEqual([(i["repo"], i["number"], i["tier"]) for i in items], [("Org/RepoY", 41, "YELLOW")])
        msgs = digest.build_daily_red_digest_messages(items, locale="zh")
        self.assertEqual(len(msgs), 1)
        self.assertIn("[YELLOW] Org/RepoY#41", msgs[0])

    def test_waiting_on_ci_timeout_appears_once_in_daily_digest(self):
        sha_ci = "1" * 40
        sha_fresh = "2" * 40
        now_dt = dt.datetime(2026, 12, 15, 8, 0, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "Org/RepoCI", "number": 70, "state": "open", "draft": False,
                "title": "Waiting on slow CI",
                "html_url": "https://github.com/Org/RepoCI/pull/70",
                "labels": [],
                "head": {"sha": sha_ci},
            },
            {
                "repo": "Org/RepoCI", "number": 71, "state": "open", "draft": False,
                "title": "Recently opened PR still under 2h",
                "html_url": "https://github.com/Org/RepoCI/pull/71",
                "labels": [],
                "head": {"sha": sha_fresh},
            },
        ]
        comments_by_pr = {
            ("Org/RepoCI", 70): [{
                "id": 701,
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": f'<!-- agentops-state {{"ci_waiting_head":"{sha_ci}","ci_waiting_since":"2026-12-15T05:00:00Z","ci_waiting_timed_out":true}} -->\n**Autoland:** waiting on CI',
            }],
            ("Org/RepoCI", 71): [{
                "id": 702,
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": f'<!-- agentops-state {{"ci_waiting_head":"{sha_fresh}","ci_waiting_since":"2026-12-15T07:30:00Z"}} -->\n**Autoland:** waiting for checks',
            }],
        }
        items = []
        owner = digest.select_daily_red_digest_items(
            prs,
            inspect_fn=lambda *_: ("waiting_on_ci", []),
            coordinator_items=items,
            comments_fn=lambda r, n: comments_by_pr.get((r, n), []),
            coordinator_login="cgl-agent-coordinator",
            now=now_dt,
            ci_wait_timeout_hours=2.0,
        )
        self.assertEqual([(i["repo"], i["number"], i["kind"], i["reason"]) for i in items], [("Org/RepoCI", 70, "waiting_on_ci", "waiting on CI")])
        self.assertEqual(owner, [])
        self.assertEqual(digest.build_daily_red_digest_messages(items), [])
        msgs = digest.build_daily_red_digest_messages(items, locale="en", coordinator=True)
        self.assertIn("for the coordinator, no action needed", msgs[0])
        self.assertEqual(len(msgs), 1)
        self.assertIn("waiting on CI", msgs[0])
        self.assertIn("Org/RepoCI#70", msgs[0])

        # Mark digested -> subsequent daily digest run on the same head must NOT include it a second time.
        patched = {}
        def fake_patch(repo, cid, body):
            patched[(repo, cid)] = body
            comments_by_pr[(repo, 70)][0]["body"] = body
            return True
        self.assertEqual(digest.mark_ci_waiting_digested(items, patch_comment_fn=fake_patch), 1)
        self.assertIn(f'"ci_waiting_digest_head":"{sha_ci}"', patched[("Org/RepoCI", 701)])
        items_second = []
        digest.select_daily_red_digest_items(
            prs,
            inspect_fn=lambda *_: ("waiting_on_ci", []),
            coordinator_items=items_second,
            comments_fn=lambda r, n: comments_by_pr.get((r, n), []),
            coordinator_login="cgl-agent-coordinator",
            now=now_dt + dt.timedelta(days=1),
            ci_wait_timeout_hours=2.0,
        )
        # PR #70 must NOT appear a second time on the same head; PR #71 appears once it crosses 2h.
        self.assertEqual([(i["repo"], i["number"]) for i in items_second], [("Org/RepoCI", 71)])


if __name__ == "__main__":
    unittest.main()
