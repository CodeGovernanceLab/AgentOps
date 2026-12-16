import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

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
        self.assertEqual(text, '🗓️ 今日待你批（1）\n'
                         '· <a href="https://github.com/Org/RepoA/pull/10">RepoA #10</a> — Non-urgent governance config')

    def test_oversized_digest_chunks_html_under_limit(self):
        many = [
            {
                "repo": f"Org/VeryLongRepositoryName{i:02d}",
                "number": 100 + i,
                "title": "<&>" * 20,
                "url": f"https://github.com/Org/VeryLongRepositoryName{i:02d}/pull/{100 + i}",
                "head_sha": f"{i:040x}",
                "reason": "changes governance code/path `.github/governance/rules.json` requiring non-urgent owner review",
            }
            for i in range(1, 101)
        ]
        msgs = digest.build_daily_red_digest_messages(many, locale="en")
        self.assertGreater(len(msgs), 1)
        total_items = 0
        for text in msgs:
            self.assertLessEqual(len(text), 3800)
            self.assertTrue(text.startswith("🗓️ Awaiting your approval today (100)\n"))
            self.assertNotIn("[head:", text)
            self.assertNotIn("<&>", text)
            self.assertTrue(text.endswith("&lt;&amp;&gt;" * 16 + "&lt;&amp;"))
            total_items += text.count("https://github.com/")
        self.assertEqual(total_items, 100)

    def test_approval_escapes_before_splitting_at_exact_limit(self):
        item = dict(repo="Org/A&B", number=1, title='<&>\n"test"', url='link?a=1&b="2"')
        items = [item, item]
        build = digest.build_daily_red_digest_messages
        message, = build(items, locale="zh")
        self.assertEqual(message, '🗓️ 今日待你批（2）' +
                         '\n· <a href="link?a=1&amp;b=&quot;2&quot;">A&amp;B #1</a> — &lt;&amp;&gt; &quot;test&quot;' * 2)
        self.assertEqual(build(items, locale="zh", max_chars=len(message)), [message])
        self.assertEqual(len(build(items, locale="zh", max_chars=len(message) - 1)), 2)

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
        self.assertIn(">RepoY #41</a> — Tighten policy rule", msgs[0])

    def test_waiting_on_ci_timeout_appears_once_in_daily_digest(self):
        sha_ci = "1" * 40
        sha_fresh = "2" * 40
        now_dt = dt.datetime(2026, 12, 15, 8, 0, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "Org/RepoCI", "number": 70, "state": "open", "draft": False,
                "created_at": "2026-12-13T06:00:00Z",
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
        msgs = digest.build_daily_red_digest_messages(items, locale="en", coordinator=True, now=now_dt)
        self.assertIn("Coordinator digest · No action needed", msgs[0])
        self.assertEqual(len(msgs), 1)
        self.assertIn("CI timeout: 1, oldest RepoCI #70 (2 days)", msgs[0])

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


class CoordinatorDigestTests(unittest.TestCase):
    now = dt.datetime(2026, 12, 16, 8, tzinfo=dt.timezone.utc)

    def item(self, num, reason="no progress (unresolved after 72 hours)", days=3):
        state = {"escalated": reason, "escalated_head": "a" * 40}
        return dict(kind="no_progress", repo="Org/Repo", number=num, reason=reason, head_sha="a" * 40,
                    created_at=(self.now - dt.timedelta(days=days)).isoformat(),
                    url=f"https://example.invalid/Org/Repo/pull/{num}", comment_id=num, state=state,
                    comment_body=digest.STATE_MARK + json.dumps(state) + " -->\nstatus")

    def render(self, items, locale="zh"):
        text, = digest.build_daily_red_digest_messages(items, coordinator=True, locale=locale, now=self.now)
        return text

    @patch.dict(os.environ, {}, clear=True)
    def test_groups_show_oldest_in_each_and_no_pr_urls_or_shas(self):
        items = [self.item(1), self.item(2, days=17),
                 self.item(3, "no progress (same failure on 2 consecutive pushes)"),
                 self.item(4, "no progress (still blocked after 4 fix rounds)"),
                 self.item(5, "waiting on CI"), self.item(6, "CI or approval evidence unavailable", 6),
                 self.item(7, "unknown reason"), self.item(8, "CI evidence unavailable")]
        self.assertEqual(self.render(items, "zh-CN").splitlines(), [
            "🧹 协调员日报 · 无需你操作", "共 8 个 PR 停滞，由协调员处理：",
            "· 3 天无进展 2 个，最久 Repo #2（17 天）",
            "· 连续失败 1 个，最久 Repo #3（3 天）",
            "· 多轮修复仍未通过 1 个，最久 Repo #4（3 天）",
            "· 等 CI 超时 3 个，最久 Repo #6（6 天）",
            "· 其他 1 个，最久 Repo #7（3 天）",
        ])
        english = self.render(items, "en")
        for label in ("No progress for 3 days", "Repeated failures", "Still blocked after repeated fixes",
                      "CI timeout", "Other"):
            self.assertIn(label, english)
        for hidden in ("https://", "Org/", "a" * 12, "unknown reason"):
            self.assertNotIn(hidden, english)

    def test_one_short_message_with_details_only_for_complete_environment(self):
        items = [self.item(i, f"no progress (unresolved after {24*i} hours)") for i in range(1, 101)]
        items[0]["repo"] = "Org/A&B"
        env = dict(GITHUB_SERVER_URL="https://example.invalid/", GITHUB_REPOSITORY="Org/A&B", GITHUB_RUN_ID="7")
        with patch.dict(os.environ, env, clear=True):
            text = self.render(items)
            self.assertIn('明细：<a href="https://example.invalid/Org/A&amp;B/actions/runs/7">', text)
            self.assertIn("A&amp;B #1", text)
            self.assertIn("其他 89 个", text)
            self.assertLessEqual(len(text.splitlines()), 15)
            self.assertLess(len(text), 4096)
            for key in env:
                with patch.dict(os.environ, {key: ""}):
                    self.assertNotIn("明细", self.render(items))

    def send(self, items, day, write, changed=False):
        def fetch(repo, number):
            item = next(i for i in items if i["number"] == number)
            return [{"id": number, "body": "changed" if changed else item["comment_body"]}]
        digest.send_coordinator_digest(items, "example", "chat", "zh", self.now + dt.timedelta(days=day),
                                       fetch, write)

    @patch.object(digest, "send_telegram_digest", return_value=True)
    def test_marker_persists_across_runs_until_change_or_seven_days(self, send):
        items = [self.item(1), self.item(2, days=9)]
        def write(repo, cid, body):
            self.assertTrue(body.endswith(" -->\nstatus"))
            state = digest.parse_coordinator_state(
                [{"body": body, "user": {"type": "Bot", "login": "coord"}}], "coord")
            self.assertEqual(state["escalated_head"], "a" * 40)
            items[cid-1].update(comment_body=body, state=state)
            return True
        self.send(items, 0, write)
        self.assertTrue(send.call_args.kwargs["html"])
        self.send(items[::-1], 6, write)
        self.assertEqual(send.call_count, 1)
        self.send(items, 7, write)
        self.assertEqual(send.call_count, 2)
        items[1]["reason"] = "no progress (still blocked after 3 fix rounds)"
        self.send(items, 8, write)
        self.assertEqual(send.call_count, 3)
        self.send(items[:1], 9, write)
        self.assertEqual(send.call_count, 4)

    @patch.object(digest, "send_telegram_digest", return_value=True)
    def test_mixed_queue_marks_ci_and_keeps_digest_marker_on_stalled_pr(self, send):
        ci = dict(self.item(1), kind="waiting_on_ci", reason="waiting on CI")
        stalled = self.item(2)
        write = Mock(return_value=True)
        self.send([ci, stalled], 0, write)
        bodies = {cid: body for repo, cid, body in (call.args for call in write.call_args_list)}
        self.assertIn('"ci_waiting_digest_head"', bodies[1])
        self.assertNotIn('"digest_hash"', bodies[1])
        self.assertIn('"digest_hash"', bodies[2])
        self.assertNotIn('"ci_waiting_digest_head"', bodies[2])
        send.assert_called_once()

    @patch.object(digest, "send_telegram_digest", side_effect=[False, True, True])
    def test_failed_send_or_changed_comment_does_not_write_marker(self, send):
        write = Mock()
        items = [self.item(1)]
        with patch("sys.stderr"):
            self.send(items, 0, write)
            self.send(items, 1, write, changed=True)
        write.assert_not_called()
        ci = dict(self.item(2), kind="waiting_on_ci", reason="waiting on CI")
        self.send([ci], 2, write)
        write.assert_called_once()
        self.assertIn('"ci_waiting_digest_head"', write.call_args.args[2])
        self.assertIn('"digest_hash"', write.call_args.args[2])

    def test_summary_without_legacy_exceptions_and_telegram_html_delivery(self):
        items = [self.item(1), self.item(2)]
        for item in items:
            item["created_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).isoformat()

        def select(prs, coordinator_items, **kwargs):
            coordinator_items.extend(items)
            return [dict(self.item(3), kind="approval", title="<&>")]
        env = dict(AGENTOPS_OWNERS="Org", TELEGRAM_BOT_TOKEN="example", TELEGRAM_CHAT_ID="chat")
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True),
              patch.object(digest, "token_for", return_value="example"),
              patch.object(digest, "list_owner_open_prs", return_value=[]),
              patch.object(digest, "select_daily_red_digest_items", side_effect=select),
              patch.object(digest, "deliver_cards", side_effect=lambda token, chat, items: items),
              patch.object(digest, "gh_get_pages", return_value=[{"id": 1, "body": items[0]["comment_body"]}]),
              patch("urllib.request.urlopen") as request, patch("builtins.print")):
            summary = Path(tmp) / "summary"
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            request.return_value.__enter__.return_value.status = 200
            self.assertEqual(digest.main(), 0)
            messages = [json.loads(call.args[0].data) for call in request.call_args_list
                        if call.args[0].method == "POST"]
            self.assertEqual([msg["parse_mode"] for msg in messages], ["HTML", "HTML"])
            self.assertIn("&lt;&amp;&gt;", messages[0]["text"])
            self.assertIn("Coordinator digest", messages[1]["text"])
            for item in items:
                self.assertIn(f"[Org/Repo#{item['number']}]({item['url']}) — {item['reason']} (5 days)",
                              summary.read_text())
            os.environ["AGENTOPS_DRY_RUN"] = "1"
            request.reset_mock()
            self.assertEqual(digest.main(), 0)
            request.assert_not_called()
            self.assertEqual(summary.read_text().count("### Coordinator digest"), 2)


if __name__ == "__main__":
    unittest.main()
