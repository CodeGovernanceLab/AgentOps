"""Daily Owner evidence and external merge-style branch update regressions."""
import hashlib
import hmac
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from test_autoland import Fake, SHA, REPO, al, b64, carry_diff, ok_run, risk_ok, pr
from gates.daily import DailyChecks, deliver_cards
from test_digest import digest


class UpdateBranchTests(unittest.TestCase):
    def verify(self, repo, n, *, changed=False, author="owner", extra=None, verified=True, include_base=False):
        # gh pr update-branch merged main after approval, outside Autoland.
        base, head = "b" * 40, "c" * 40
        timeline = [
            {"event": "committed", "sha": SHA},
            {"event": "labeled", "actor": {"login": author, "type": "User"},
             "label": {"name": "owner-approved"}, "id": 77},
            {"event": "committed", "sha": head},
        ] + (extra or [])
        if include_base:
            timeline.insert(2, {"event": "committed", "sha": base})
        gh = Fake({
            f"/repos/{repo}/issues/{n}/timeline": timeline,
            f"/repos/{repo}/commits/{head}": {
                "parents": [{"sha": SHA}, {"sha": base}],
                "committer": {"login": "web-flow"}, "commit": {"verification": {"verified": verified}},
            },
            f"/repos/{repo}/compare/{base}...{SHA}": carry_diff(),
            f"/repos/{repo}/compare/{base}...{head}": carry_diff(
                index="3333333..4444444", start=74, context="moved", body=("-old", "+new " if changed else "+new")),
        })
        st = {}
        coord = al.Coordinator({"AGENTOPS_OWNER_LOGIN": "owner"})
        live = pr(head={"sha": head}, base={"ref": "main", "sha": base})
        result = coord.is_owner_approved(gh, repo, n, head, {"owner-approved"}, {}, st=st, pr=live)
        self.assertEqual(gh.writes, [])
        if result:
            self.assertEqual(st["owner_approval_carried"]["old_head"], SHA)
            self.assertEqual(st["owner_approval_carried"]["new_head"], head)
        return result

    def test_agentops_123_and_qrs_1439_without_staged_patch_id(self):
        for repo, number in (("org/AgentOps", 123), ("org/QRS", 1439)):
            with self.subTest(repo=repo), patch.dict("os.environ", GITHUB_REPOSITORY="org/AgentOps"):
                self.assertTrue(self.verify(repo, number))
                self.assertTrue(self.verify(repo, number, include_base=True))
                self.assertFalse(self.verify(repo, number, changed=True))
                self.assertFalse(self.verify(repo, number, author="other"))
                self.assertFalse(self.verify(repo, number, verified=False))
                self.assertFalse(self.verify(repo, number, extra=[{"event": "head_ref_force_pushed"}]))


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.state = {"escalated_head": SHA, "card_urgency": "daily_digest", "escalated": "changes governance code"}
        self.pull = pr(number=8, repo=REPO, labels=[{"name": "needs-human"}])
        self.timeline = []
        self.runs = [ok_run]
        self.gh = Fake({
            f"/repos/{REPO}/issues/8/timeline": self.timeline,
            f"/repos/{REPO}/contents/.github/governance/policy.json": b64({"autoland": {"required_checks": ["test"]}}),
            f"/repos/{REPO}/commits/{SHA}/check-runs": {"check_runs": self.runs},
            f"/repos/{REPO}/commits/{SHA}/statuses": [dict(risk_ok, state="pending")],
        })
        self.checks = DailyChecks({"AGENTOPS_OWNER_LOGIN": "owner"}, token_fn=lambda *_: "test",
                                  client=lambda _: self.gh, dry=True)

    def select(self):
        self.other = []
        comment = {"user": {"type": "Bot", "login": "cgl-agent-coordinator[bot]"},
                   "body": al.STATE_MARK + json.dumps(self.state) + " -->"}
        return digest.select_daily_red_digest_items([self.pull], comments_fn=lambda *_: [comment],
                                                    inspect_fn=self.checks.inspect, coordinator_items=self.other)

    def test_required_context_must_exist_and_pass(self):
        self.assertEqual(self.select()[0]["required"], ["test"])
        for run in [dict(ok_run, name="optional"), dict(ok_run, conclusion="failure"),
                    dict(ok_run, status="in_progress", conclusion=None)]:
            self.runs[:] = [run]
            self.assertEqual(self.select(), [])
            self.assertEqual(self.other[0]["kind"], "waiting_on_ci")
        self.runs[:] = []
        self.assertEqual(self.select(), [])
        self.runs[:] = [ok_run]
        self.state["required_checks"] = ["private-check"]
        self.assertEqual(self.select(), [])

    def test_daily_checks_require_both_rulesets_and_branch_protection(self):
        self.gh.routes[f"/repos/{REPO}/rules/branches/main"] = [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "lint"}]}}
        ]
        self.gh.routes[f"/repos/{REPO}/branches/main/protection/required_status_checks"] = {
            "contexts": ["build"], "checks": [{"context": "docs"}],
        }
        for name in ("lint", "build", "docs"):
            self.assertEqual(self.select(), [])
            self.runs.append(dict(ok_run, name=name))
        self.assertEqual(self.select()[0]["required"], ["build", "docs", "lint", "test"])

    def test_daily_checks_do_not_cache_a_failed_lookup(self):
        with patch.object(self.gh, "call", side_effect=[(200, []), (503, None)]):
            with self.assertRaisesRegex(ValueError, "branch rules unavailable"):
                self.select()
        self.assertEqual(self.select()[0]["required"], ["test"])

    def test_no_progress_and_closed_are_never_approvals(self):
        self.state["escalated"] = "no progress (same failure)"
        self.assertEqual(self.select(), [])
        self.assertEqual(self.other[0]["kind"], "no_progress")
        self.pull["state"] = "closed"
        self.assertEqual(self.select(), [])
        self.assertFalse(self.other)

    def test_valid_approval_excluded_but_stale_label_needs_renewal(self):
        self.pull["labels"].append({"name": "owner-approved"})
        self.timeline.extend([{"event": "committed", "sha": SHA},
                              {"event": "labeled", "actor": {"type": "User", "login": "owner"},
                               "label": {"name": "owner-approved"}}])
        self.assertEqual(self.select(), [])
        self.timeline[0]["sha"] = "d" * 40
        self.assertTrue(self.select()[0]["stale"])
        self.assertFalse(self.gh.writes)

    def test_delivery_signs_only_for_the_registered_router_and_falls_back_per_item(self):
        with patch("urllib.request.urlopen", return_value=io.BytesIO(
                b'{"result":{"url":"https://router.example/telegram"}}')) as urlopen, patch(
                "urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"handled":[0,1]}')
            self.assertEqual(deliver_cards("example", "chat", [{}, {}, {"id": 3}]), [{"id": 3}])
            info_req = urlopen.call_args.args[0]
            self.assertEqual(info_req.get_header("User-agent"), "agentops-digest/1.0")
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://router.example/daily")
            self.assertEqual(req.get_header("User-agent"), "agentops-digest/1.0")
            mac = hmac.new(b"example", b"agentops-daily\n" + req.data, hashlib.sha256).hexdigest()
            self.assertEqual(req.get_header("X-agentops-digest"), "sha256=" + mac)
            self.assertNotIn(b"example", req.data)

    def test_delivery_logs_redacted_warning_on_router_http_error(self):
        err = urllib.error.HTTPError("https://router.example/daily", 403, "Forbidden", {}, None)
        stderr = io.StringIO()
        with patch("urllib.request.urlopen", return_value=io.BytesIO(
                b'{"result":{"url":"https://router.example/telegram"}}')), patch(
                "urllib.request.build_opener") as opener, patch("sys.stderr", stderr):
            opener.return_value.open.side_effect = err
            self.assertEqual(deliver_cards("secret-token-value", "chat", [{"id": 1}]), [{"id": 1}])
        log = stderr.getvalue()
        self.assertIn("HTTPError 403", log)
        self.assertNotIn("secret-token-value", log)
        self.assertNotIn("router.example", log)


class WorkflowNotificationTests(unittest.TestCase):
    def test_unexpected_disables_alert_but_completed_ops_do_not_repeat(self):
        end = digest.parse_iso("2026-12-15T01:00:00Z")
        workflows = [
            {"state": state, "path": name + ".yml", "updated_at": "2026-12-15T00:10:10Z"}
            for state, name in (("disabled_inactivity", "auto"), ("disabled_manually", "manual"),
                                ("disabled_manually", "requested"), ("active", "active"))
        ]
        ops = {"user": {"type": "Bot", "login": "coord[bot]"}, "created_at": "2026-12-15T00:10:15Z",
               "body": "Autoland:\n- `disable requested.yml` on `main`: done"}
        forged = {**ops, "user": {"type": "User", "login": "coord"}, "body": ops["body"].replace("requested", "manual")}
        with patch.object(digest, "gh_get_pages", side_effect=[workflows, [ops, forged]]):
            alerts = list(digest.recent_disables(REPO, "example", "coord", end))
        self.assertEqual(len(alerts), 2)
        self.assertTrue(all("⚠️" in msg for msg in alerts))
        self.assertIn("auto.yml", alerts[0])
        self.assertIn("manual.yml", alerts[1])

    def test_only_successful_builder_ops_with_note_are_queued(self):
        for login, note, status, post_status, expected in [
            ("builder[bot]", "per Owner decision", 204, 201, True),
            ("builder[bot]", "per Owner decision", 204, 503, True),
            ("builder[bot]", " ", 204, 201, False),
            ("builder[bot]", "per Owner decision", 500, 201, False),
            ("other[bot]", "per Owner decision", 204, 201, False),
        ]:
            issue = {"number": 42, "state": "open", "user": {"login": login, "type": "Bot"},
                     "labels": [{"name": "agentops:disable"}, {"name": "agentops:enable/other.yml"}],
                     "body": f"agentops-workflow: test.yml\nNote: {note}"}
            gh = Fake({
                f"/repos/{REPO}": {"default_branch": "main"},
                f"/repos/{REPO}/issues/42": issue,
                ("status", "POST", f"/repos/{REPO}/issues/42/comments"): post_status,
                f"/repos/{REPO}/contents/.github/governance/autoland.json": b64({"ops_toggle": ["test.yml", "other.yml"]}),
                ("status", "PUT", f"/repos/{REPO}/actions/workflows/test.yml/disable"): status,
                ("status", "PUT", f"/repos/{REPO}/actions/workflows/other.yml/enable"): status,
            })
            alerts = []
            coordinator = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_BUILDER_LOGIN": "builder",
                                          "AGENTOPS_AUTHORS": login}, token_fn=lambda *_: "fake", client=lambda _: gh,
                                         notify_fn=alerts.append, out=lambda *_: None)
            coordinator.ops_request(REPO, issue)
            body = next(b["body"] for m, path, b in gh.writes if path.endswith("/comments"))
            self.assertEqual("<!-- agentops-ops " in body, expected)
            if expected:
                self.assertIn('["disable", "test.yml"]', body)
                self.assertIn('["enable", "other.yml"]', body)
                self.assertIn('"note": "per Owner decision"', body)
            self.assertEqual(len(alerts), int(status == 204 and (not expected or post_status >= 300)))
