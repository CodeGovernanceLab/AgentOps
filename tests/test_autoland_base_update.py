"""Autoland behind-base branch update tests (split from test_autoland.py)."""

import json
import unittest
from unittest.mock import patch

from test_autoland import (
    REPO, SHA, ai_ok, al, bad_run, carry_diff, ok_run, pr, receipt, risk_ok, routes, run,
)


class BaseUpdateTests(unittest.TestCase):
    base = "d" * 40
    preview = "f" * 40
    update = ("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA})
    bot = {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}
    outdated = "Base branch advanced since this head was built; update the branch first"

    def test_save_state_compares_the_whole_body_and_keeps_cache_current(self):
        coord, fake, _ = run(routes(pr(draft=True)))
        state = {"ai_summary": "ok"}
        coord.save_state(fake, REPO, 1, None, state, "waiting")
        method, path, posted = fake.writes.pop()
        self.assertEqual((method, path), ("POST", f"/repos/{REPO}/issues/1/comments"))
        cid, loaded = coord.state(fake, REPO, 1, comments=[dict(posted, id=42, user=self.bot)])
        coord.save_state(fake, REPO, 1, cid, loaded, "waiting")
        self.assertEqual(fake.writes, [])
        coord.save_state(fake, REPO, 1, cid, loaded, "changed")
        coord.save_state(fake, REPO, 1, cid, loaded, "changed")
        self.assertEqual(fake.writes, [
            ("PATCH", f"/repos/{REPO}/issues/comments/42", {"body": posted["body"].replace("waiting", "changed")})
        ])

    def gate_run(self, *, owner=False, comments=(), extra=None, reasons=(), statuses=(), runs=(ok_run,)):
        pull = pr(base={"ref": "main", "sha": self.base}, merge_commit_sha=self.preview,
                  labels=[{"name": "owner-approved"}] if owner else [])
        data = {
            f"/repos/{REPO}/issues/1/timeline": [
                {"event": "committed", "sha": SHA},
                {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss"}},
            ],
            f"/repos/{REPO}/git/ref/heads/main": {"object": {"sha": self.base}},
            f"/repos/{REPO}/git/commits/{self.preview}": {"parents": [{"sha": self.base}, {"sha": SHA}]},
            f"/repos/{REPO}/compare/{self.base}...{SHA}": carry_diff(),
            f"/repos/{REPO}/compare/{self.base}...{self.preview}": carry_diff(start=42),
            **(extra or {}),
        }
        policy = {"autoland": {"ai_review_wait_minutes": 0}}
        r = routes(pull, runs, statuses, comments, policy, private=True, extra=data)
        verdict = {"verdict": "block", "reasons": [self.outdated, "No AI review receipt (advisory)", *reasons]}
        script = f"print({json.dumps(verdict)!r})".encode()
        with patch.object(al, "load_private_gate", return_value=(script, "")):
            return run(r)[1:]

    def state_comment(self, fake):
        bodies = [b["body"] for m, _, b in fake.writes
                  if m == "POST" and b.get("body", "").startswith(al.STATE_MARK)]
        self.assertEqual(len(bodies), 1)
        return {"id": 42, "user": self.bot, "body": bodies[0]}

    def test_gate_base_only_updates_once_per_head_with_advisory_note(self):
        for owner in (False, True):
            with self.subTest(owner=owner):
                fake, result = self.gate_run(owner=owner)
                self.assertIn("updated", result)
                self.assertEqual(fake.writes.count(self.update), 1)
                comment = self.state_comment(fake)
                if owner:
                    self.assertIn("owner_approved_carry", comment["body"])
                    self.assertIn(al.normalized_patch_id(carry_diff()), comment["body"])
                again, _ = self.gate_run(owner=owner, comments=[comment])
                self.assertEqual(again.writes, [])

    def test_gate_updates_an_old_base_before_it_renews_the_label(self):
        fake, result = self.gate_run(reasons=["Protected paths need a live owner-approved or agent-approved label"])
        self.assertIn("updated", result)
        self.assertEqual(fake.writes.count(self.update), 1)
        self.assertFalse([w for w in fake.writes if w[1].endswith("/labels")])

    def test_owner_update_uses_the_live_base_when_the_pull_request_reports_an_old_one(self):
        # GitHub keeps pr.base.sha at the last push, so after a sibling merged it is behind main.
        live = "9" * 40
        fake, result = self.gate_run(owner=True, extra={
            f"/repos/{REPO}/git/ref/heads/main": {"object": {"sha": live}},
            f"/repos/{REPO}/git/commits/{self.preview}": {"parents": [{"sha": live}, {"sha": SHA}]},
            f"/repos/{REPO}/compare/{live}...{SHA}": carry_diff(),
            f"/repos/{REPO}/compare/{live}...{self.preview}": carry_diff(start=42),
        })
        self.assertIn("updated", result)
        self.assertEqual(fake.writes.count(self.update), 1)
        self.assertIn(f'"base_sha": "{live}"', self.state_comment(fake)["body"])

    def test_owner_update_waits_for_a_lagging_preview_and_then_asks(self):
        preview_commit = f"/repos/{REPO}/git/commits/{self.preview}"
        for extra in (
            {preview_commit: None},
            {preview_commit: {"parents": [{"sha": self.base}, {"sha": "1" * 40}]}},
            {f"/repos/{REPO}/git/ref/heads/main": {"object": {"sha": "2" * 40}}},
        ):
            with self.subTest(extra=extra):
                fake, result = self.gate_run(owner=True, extra=extra)
                self.assertEqual(result, "wait")
                self.assertNotIn(self.update, fake.writes)
                comment = self.state_comment(fake)
                self.assertNotIn("owner_approved_carry", comment["body"])
                # An earlier wait of the same head for something else does not count.
                old = al.iso(al.now() - al.timedelta(hours=9))
                _, state = al.Coordinator({}).state(fake, REPO, 1, comments=[comment])
                for hours, expected in ((1, "wait"), (3, "needs human")):
                    since = (al.now() - al.timedelta(hours=hours)).isoformat()
                    aged = {**state, "waiting_head": SHA, "waiting_since": old, "preview_wait": {"head": SHA, "since": since}}
                    again, result = self.gate_run(owner=True, extra=extra, comments=[
                        dict(comment, body=f"{al.STATE_MARK}{al.dump_state(aged)} -->")])
                    self.assertIn(expected, result)
                    self.assertNotIn(self.update, again.writes)

    def test_owner_update_also_works_in_the_coordinator_repository(self):
        with patch.dict("os.environ", GITHUB_REPOSITORY=REPO):
            fake, result = self.gate_run(owner=True)
        self.assertIn("updated", result)
        self.assertEqual(fake.writes.count(self.update), 1)

    def test_owner_update_stops_before_context_drift(self):
        # Only a nearby context line changed on base. The +/- lines still match.
        drift = carry_diff().replace(" keep\n", " nearby\n", 1)
        preview_diff = f"/repos/{REPO}/compare/{self.base}...{self.preview}"
        for extra in (
            {preview_diff: drift},
            {preview_diff: None},
            {f"/repos/{REPO}/git/ref/heads/main": None},
        ):
            with self.subTest(extra=extra):
                fake, result = self.gate_run(owner=True, extra=extra)
                self.assertIn("needs human", result)
                self.assertNotIn(self.update, fake.writes)
                body = self.state_comment(fake)["body"]
                self.assertIn("update branch manually", body)
                self.assertNotIn("owner_approved_carry", body)

    def test_private_update_rechecks_actual_merge_after_matching_preview(self):
        fake, _ = self.gate_run(owner=True, extra={("status", *self.update[:2]): 202})
        self.assertIn(self.update, fake.writes)
        comment = self.state_comment(fake)
        coord = al.Coordinator({"AGENTOPS_OWNER_LOGIN": "boss"})
        # The base can advance between preflight and the asynchronous update.
        base, head = "b" * 40, "e" * 40
        pull = pr(head={"sha": head}, base={"ref": "main", "sha": base})
        fake.routes[f"/repos/{REPO}/compare/{base}...{SHA}"] = carry_diff()
        fake.routes[f"/repos/{REPO}/issues/1/timeline"].append({"event": "committed", "sha": head})
        fake.routes[f"/repos/{REPO}/commits/{head}"] = {
            "parents": [{"sha": SHA}, {"sha": base}],
            "committer": {"login": "web-flow"}, "commit": {"verification": {"verified": True}},
        }
        for diff, expected in (
            (carry_diff(start=42), True),
            (carry_diff(start=42).replace(" keep\n", " nearby\n", 1), False),
            (carry_diff(start=42, body=("-old", "+edited")), False),
        ):
            with self.subTest(diff=diff):
                _, state = coord.state(fake, REPO, 1, comments=[comment])
                fake.routes[f"/repos/{REPO}/compare/{base}...{head}"] = diff
                approved = coord.is_owner_approved(fake, REPO, 1, head, {"owner-approved"}, {},
                                                   st=state, pr=pull)
                self.assertEqual(approved, expected)
                self.assertEqual("owner_approval_carried" in state, expected)

    def test_gate_label_from_an_older_head_is_renewed_once(self):
        need = "Protected paths need a live owner-approved or agent-approved label"
        labels = f"/repos/{REPO}/issues/1/labels"
        verdict = {"verdict": "block", "reasons": [need]}
        script = f"print({json.dumps(verdict)!r})".encode()

        def evaluate(pull, comments=()):
            data = routes(pull, [ok_run], [], comments, {"autoland": {"ai_review_wait_minutes": 0}}, private=True)
            with patch.object(al, "load_private_gate", return_value=(script, "")):
                return run(data)[1:]

        fake, result = evaluate(pr())
        self.assertEqual((result, fake.writes), ("labeled agent-approved", [("POST", labels, {"labels": ["agent-approved"]})]))
        stale = pr(labels=[{"name": "agent-approved"}])
        fake, result = evaluate(stale)
        self.assertEqual(result, "labeled agent-approved")
        self.assertEqual(fake.writes[:2], [("DELETE", f"{labels}/agent-approved", None), ("POST", labels, {"labels": ["agent-approved"]})])
        # The gate still refuses the renewed label: no second renewal, the author is asked.
        again, result = evaluate(stale, comments=[self.state_comment(fake)])
        self.assertIn("needs fix", result)
        self.assertFalse([w for w in again.writes if w[1].endswith("/agent-approved")])

    def test_gate_update_refused_escalates_once_without_carry(self):
        for owner in (False, True):
            with self.subTest(owner=owner):
                fake, result = self.gate_run(owner=owner, extra={("status", *self.update[:2]): 422})
                self.assertIn("needs human", result)
                self.assertEqual(fake.writes.count(self.update), 1)
                comment = self.state_comment(fake)
                self.assertIn("422", comment["body"])
                self.assertIn('"escalated_can_approve": false', comment["body"])
                cards = [b["body"] for _, _, b in fake.writes if b and "Owner Decision Card" in b.get("body", "")]
                self.assertEqual(len(cards), 1)
                self.assertIn("Update the branch manually", cards[0])
                self.assertNotIn("owner_approved_carry", comment["body"])
                again, result = self.gate_run(owner=owner, comments=[comment])
                self.assertIn("needs human", result)
                self.assertNotIn(self.update, again.writes)
                self.assertFalse(any(b and "body" in b for _, _, b in again.writes))

    def test_behind_and_blocked_share_attempt_until_head_changes(self):
        fake, _ = self.gate_run()
        comment = self.state_comment(fake)
        pull = pr(mergeable_state="behind")
        _, again, result = run(routes(pull, [ok_run], comments=[receipt(), comment]))
        self.assertEqual(result, "wait")
        self.assertNotIn(self.update, again.writes)
        new_sha = "c" * 40
        pull["head"]["sha"] = new_sha
        _, changed, _ = run(routes(
            pull, comments=[comment], policy={"autoland": {"ai_review_wait_minutes": 0}},
            extra={f"/repos/{REPO}/commits/{new_sha}/check-runs": {"check_runs": [ok_run]}},
        ))
        self.assertIn(("PUT", self.update[1], {"expected_head_sha": new_sha}), changed.writes)

    def test_gate_outdated_does_not_override_other_blockers(self):
        outdated = dict(risk_ok, state="failure", description="R1: base-outdated")
        for kwargs in ({"runs": [bad_run]}, {"reasons": ["tests failed"], "statuses": [outdated]},
                       {"statuses": [dict(ai_ok, state="failure", description="review failed")]}):
            with self.subTest(kwargs=kwargs):
                fake, result = self.gate_run(**kwargs)
                self.assertIn("needs fix", result)
                self.assertNotIn(self.update, fake.writes)

    def test_owner_approved_funds_path_pr_is_updated_when_the_approval_carries(self):
        funds = {"filename": "src/interactive_brokers_platform/application/rebalance.py", "status": "modified"}
        fake, result = self.gate_run(owner=True, extra={f"/repos/{REPO}/pulls/1/files": [funds]})
        self.assertIn("updated owner-approved branch", result)
        self.assertIn(self.update, fake.writes)

    def test_blocked_statuses_require_only_base_failures(self):
        ai = dict(ai_ok, state="failure", description="base-outdated: re-evaluate")
        risk = dict(risk_ok, state="failure", description="R1: base-outdated")
        for signals in ([ai], [risk], [ai, risk]):
            _, fake, result = run(routes(pr(), [ok_run], signals))
            self.assertIn("updated", result)
            self.assertIn(self.update, fake.writes)
        for pull, runs, statuses in (
            (pr(), [bad_run], [risk]),
            (pr(), [ok_run], [risk, dict(ai, context="pr-template")]),
            (pr(), [ok_run], [ai, dict(risk, description="needs owner-approved")]),
            (pr(mergeable_state="dirty"), [ok_run], [ai]),
            (pr(labels=[{"name": "needs-human"}]), [ok_run], [risk]),
        ):
            _, fake, _ = run(routes(pull, runs, statuses))
            self.assertNotIn(self.update, fake.writes)

if __name__ == "__main__":
    unittest.main()
