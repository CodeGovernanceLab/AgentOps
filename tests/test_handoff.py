"""Offline checks for review outages, owner decisions, and merged topic cleanup."""
import json
import unittest
from test_autoland import (ROOT, REPO, REVIEWER, SHA, al, ai_ok, ok_run, pr, risk_ok, routes, run, vote)


class HandoffTests(unittest.TestCase):
    def test_merges_green_public_pr_pinned_to_head(self):
        _, fake, res = run(self.merge_routes())
        self.assertTrue(res.startswith("merged"))
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": SHA}), fake.writes)
        self.assertIn(("DELETE", f"/repos/{REPO}/git/refs/heads/feat/x", None), fake.writes)

    def test_pending_uses_existing_wait_budget_and_alerts_once(self):
        pending_review = dict(ai_ok, state="pending")
        running = dict(ok_run, status="in_progress", conclusion=None)
        for pull, checks, statuses in [
            (pr(), [ok_run], [pending_review]),
            (pr(), [running], [ai_ok]),
            (pr(), [ok_run], [dict(risk_ok, state="pending")]),
            (pr(mergeable_state="unknown"), [ok_run], [ai_ok]),
        ]:
            with self.subTest(merge=pull["mergeable_state"], checks=checks, statuses=statuses):
                data = routes(pull, checks, statuses)
                _, fake, result = run(data)
                self.assertEqual(result, "wait")
                self.assertEqual(len(fake.writes), 1)
                method, path, body = fake.writes[0]
                self.assertEqual((method, path), ("POST", f"/repos/{REPO}/issues/1/comments"))
                self.assertIn('"waiting_head": "' + SHA + '"', body["body"])
                st = {"waiting_head": SHA, "waiting_since": "2000-01-01T00:00:00Z"}
                state = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                         "body": f"{al.STATE_MARK}{json.dumps(st)} -->"}
                data[f"/repos/{REPO}/issues/1/comments"] = [state]
                _, fake, result = run(data)
                self.assertIn("waiting too long", result)
                self.assertIn(("POST", f"/repos/{REPO}/issues/1/labels", {"labels": ["needs-human"]}), fake.writes)
                self.assertFalse(any(path.endswith("/merge") for _, path, _ in fake.writes))
                state.update(next(body for method, _, body in fake.writes if method == "PATCH"))
                pull["labels"] = [{"name": "needs-human"}]
                self.assertEqual(run(data)[1].writes, [])

    def test_new_head_resets_pending_timeout(self):
        old = {"waiting_head": "f" * 40, "waiting_since": "2000-01-01T00:00:00Z"}
        state = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                 "body": f"{al.STATE_MARK}{json.dumps(old)} -->"}
        _, fake, result = run(routes(pr(), [ok_run], [dict(ai_ok, state="pending")], comments=[state]))
        self.assertEqual(result, "wait")
        self.assertEqual(len(fake.writes), 1)
        self.assertIn('"waiting_head": "' + SHA + '"', fake.writes[0][2]["body"])
        self.assertNotIn(old["waiting_since"], fake.writes[0][2]["body"])

    def test_same_risk_is_announced_once_per_ready_revision(self):
        reason = "merging this repository deploys; owner approval needed"
        for prior, expected in [(None, 1), ("b" * 40, 1), (SHA, 0)]:
            state = {"escalated": reason, "owner_card_head": prior}
            comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                       "body": f"{al.STATE_MARK}{json.dumps(state)} -->"}
            _, fake, result = run(routes(
                pr(labels=[{"name": "needs-human"}]), [ok_run], [ai_ok, risk_ok],
                comments=[vote(), vote(2), comment], policy={"autoland": {"merge_deploys": True}},
            ))
            self.assertIn("deploys", result)
            cards = [body["body"] for method, path, body in fake.writes
                     if method == "POST" and path.endswith("/comments") and "Owner Decision Card" in body["body"]]
            self.assertEqual(len(cards), expected)
            if cards:
                self.assertIn("**Revision**: " + SHA, cards[0])
                self.assertIn("**Decision**: owner", cards[0])
                self.assertTrue(any(method == "PATCH" and '"owner_card_head": "' + SHA + '"' in body["body"]
                                    for method, _, body in fake.writes))

    def test_escalation_includes_owner_decision_card(self):
        rich_pr = pr(changed_files=4, additions=82, deletions=15)
        _, fake, res = run(routes(rich_pr, [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": True}}))
        self.assertIn("deploys", res)
        comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
        card = next(b for b in comments if "Owner Decision Card" in b)
        self.assertIn("@boss needs a human:", card)
        self.assertIn("4 file(s) (+82/-15)", card)
        self.assertIn("1 passed, 0 failed", card)
        self.assertIn("clean (0 blocking findings)", card)
        self.assertIn("`owner-approved`", card)

        # Real blocking findings and failing checks render accurately without hardcoded "clean".
        fail_run = {"name": "unit", "status": "completed", "conclusion": "failure"}
        card_stuck = al.Coordinator.format_decision_card(
            "boss",
            "no progress (same failure)",
            blockers=["finding [HIGH] `a.py`: bug"],
            context={"pr": rich_pr, "runs": [ok_run, fail_run], "statuses": {"risk-gate": {"state": "failure"}}, "found": ["finding [HIGH] `a.py`: bug"]},
        )
        self.assertIn("1 passed, 2 failed", card_stuck)
        self.assertIn("1 blocking finding(s)", card_stuck)
        self.assertIn("Review blockers below", card_stuck)

        # Workflow-403 escalation renders manual merge guidance instead of owner-approved.
        card_wf = al.Coordinator.format_decision_card(
            "boss",
            "modifies .github/workflows (GitHub refused the merge with 403; owner must merge manually)",
            context={"pr": rich_pr, "runs": [ok_run], "statuses": {}, "found": []},
        )
        self.assertIn("must merge manually", card_wf)
        self.assertNotIn("Add `owner-approved`", card_wf)
        # Workflow edits needing approval: the owner adds the label and Autoland merges.
        card_wf_ok = al.Coordinator.format_decision_card(
            "boss", "modifies .github/workflows beyond pure SHA pin updates (x); owner approval needed",
            context={"pr": rich_pr, "runs": [ok_run], "statuses": {}, "found": []},
        )
        self.assertIn("Add `owner-approved` only after checking this head", card_wf_ok)
        self.assertNotIn("must merge manually", card_wf_ok)

        # Non-contextual escalations stay concise without stub placeholder rows.
        plain = al.Coordinator.format_decision_card("boss", "private gate missing")
        self.assertNotIn("Owner Decision Card", plain)
        self.assertEqual(plain, "@boss needs a human: private gate missing.")

    def test_no_approval_prompt_for_unready_or_unverified_changes(self):
        for pr_info, statuses, findings in [
            (pr(draft=True), {}, []), (pr(mergeable_state="behind"), {}, []),
            (pr(), {"ai-review": {"state": "pending"}}, []),
            (pr(), {"pr-template": {"state": "failure"}}, []),
            (pr(), {"risk-gate": {"state": "failure", "description": "R2: base-outdated"}}, []),
            (pr(), {}, None), (pr(), {}, ["unresolved"]),
        ]:
            with self.subTest(statuses=statuses):
                card = al.Coordinator.format_decision_card(
                    "boss", "changes owner paths: policy", context={
                        "pr": pr_info, "runs": [ok_run], "statuses": statuses, "found": findings})
                self.assertNotIn("Add `owner-approved`", card)
                self.assertIn("Decision**: hold", card)
        ready = al.Coordinator.format_decision_card(
            "boss", "risk-gate: R2: needs owner-approved",
            context={"pr": pr(), "runs": [ok_run], "statuses": {"risk-gate": {
                "state": "failure", "description": "R2: needs owner-approved"}}, "found": []})
        self.assertIn("Decision**: owner", ready)
        self.assertIn("1 passed, 0 failed", ready)
        self.assertIn(SHA, ready)
        self.assertNotIn("single `git revert`", ready)

    def test_decision_card_matches_router_fixture(self):
        # The router parses this card for Telegram alerts (router/test/fixtures/decision-card.md).
        # If the card changes, regenerate the fixture so the router test checks the new layout.
        card = al.Coordinator.format_decision_card(
            "boss", "changes owner paths: .github/CODEOWNERS",
            context={"pr": pr(changed_files=4, additions=82, deletions=15), "runs": [ok_run], "statuses": {}, "found": []})
        fixture = (ROOT / "router/test/fixtures/decision-card.md").read_text()
        self.assertEqual(card + "\n", fixture)


    def merge_routes(self):
        pull = pr()
        pull["head"]["repo"]["fork"] = False
        return routes(pull, [ok_run], [ai_ok, risk_ok], extra={
            f"/repos/{REPO}/branches/feat%2Fx": {"name": "feat/x", "protected": False, "commit": {"sha": SHA}},
            f"/repos/{REPO}/pulls": [],
            ("status", "DELETE", f"/repos/{REPO}/git/refs/heads/feat/x"): 204,
        })

    def test_keep_topic_when_upstream_dependencies_cannot_be_checked(self):
        for fork in (True, None):
            r = self.merge_routes()
            r[f"/repos/{REPO}/pulls/1"]["head"]["repo"]["fork"] = fork
            _, fake, result = run(r)
            self.assertTrue(result.startswith("merged"))
            self.assertFalse(any(m == "DELETE" for m, _, _ in fake.writes))

    def test_keep_changed_protected_missing_shared_or_unconfirmed_topic(self):
        path = f"/repos/{REPO}/branches/feat%2Fx"
        cases = [
            {path: {"name": "feat/x", "protected": False, "commit": {"sha": "f" * 40}}},
            {path: {"name": "feat/x", "protected": True, "commit": {"sha": SHA}}},
            {path: None}, {f"/repos/{REPO}/pulls": [pr()]},
            {f"/repos/{REPO}/pulls": None}, {"merged": False},
        ]
        for updates in cases:
            with self.subTest(case=updates):
                _, fake, result = run({**self.merge_routes(), **updates})
                self.assertFalse(any(m == "DELETE" for m, _, _ in fake.writes))
                if updates.get("merged") is False:
                    self.assertFalse(result.startswith("merged"))

    def test_wait_on_unavailable_service_without_disclosing_credentials_or_requesting_approval(self):
        def notice(user=REVIEWER, sha=SHA):
            marker = dict(status="fallback_unavailable", commit_sha=sha, provider="example", reason="quota_exhausted")
            return {"user": user, "body": "<!-- ai-review-status:v1 " + json.dumps(marker) + " -->"}
        for event, unavailable in [
                (notice(), True), (notice(sha="f" * 40), False),
                (notice(user={"login": "unknown[bot]", "type": "Bot"}), False),
                (notice(user=dict(REVIEWER, type="User")), False)]:
            for statuses in [[], [dict(ai_ok, state="pending")]]:
                _, fake, result = run(routes(pr(), [ok_run], statuses, comments=[event]))
                self.assertEqual(result, "wait")
                self.assertEqual(len(fake.writes), 1)
                body = fake.writes[0][2]["body"]
                self.assertEqual("review service unavailable" in body, unavailable)
                for private in ["example", "quota_exhausted", "owner-approved", "needs-fix"]:
                    self.assertNotIn(private, body)

    def test_wait_message_updates_once_without_extending_timeout(self):
        old = {"waiting_head": SHA, "waiting_since": al.iso(al.now())}
        state = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                 "body": f"{al.STATE_MARK}{json.dumps(old)} -->"}
        marker = dict(status="fallback_unavailable", commit_sha=SHA)
        event = {"user": REVIEWER, "body": "<!-- ai-review-status:v1 " + json.dumps(marker) + " -->"}
        data = routes(pr(), [ok_run], [], comments=[state, event])
        _, fake, result = run(data)
        self.assertEqual(result, "wait")
        self.assertEqual(len(fake.writes), 1)
        self.assertEqual(fake.writes[0][0], "PATCH")
        state.update(fake.writes[0][2])
        self.assertIn(old["waiting_since"], state["body"])
        self.assertIn("review service unavailable", state["body"])
        self.assertEqual(run(data)[1].writes, [])

    def test_cleanup_checks_both_sides_and_handles_a_refusal(self):
        data = self.merge_routes()
        target = f"/repos/{REPO}/git/refs/heads/feat/x"
        data["status", "DELETE", target] = 403
        _, fake, result = run(data)
        self.assertTrue(result.startswith("merged"))
        self.assertIn("deletion unconfirmed", result)
        self.assertEqual(fake.writes.count(("DELETE", target, None)), 1)
        coordinator, fake, _ = run(routes(pr(draft=True)))
        seen = []
        def check(query):
            seen.append(query)
            return [] if "head=" in query else [pr()]
        fake.get = check
        self.assertIn("retained", coordinator.cleanup_topic(fake, REPO, data[f"/repos/{REPO}/pulls/1"]))
        self.assertIn("head=acme%3Afeat%2Fx", seen[0])
        self.assertIn("base=feat%2Fx", seen[1])
        self.assertFalse(fake.writes)

    def test_later_receipts_supersede_an_outage_notice(self):
        reviewer = {"login": "acme-review-1[bot]", "type": "Bot"}
        event = {"user": reviewer, "body": '<!-- ai-review-status:v1 ' + json.dumps(
            {"status": "fallback_unavailable", "commit_sha": SHA}) + ' -->'}
        _, _, result = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[event, vote(), vote(2)]))
        self.assertTrue(result.startswith("merged"))
