"""A behind branch is updated once before its failed checks go to the author agent."""

import json
import unittest

from test_autoland import GHA, REPO, SHA, ai_ok, al, bad_run, ok_run, pr, risk_ok, routes, run

UPDATE = ("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA})
COMPARE = f"/repos/{REPO}/compare/main...{SHA}"
BOT = {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}


class RefreshBeforeFixTests(unittest.TestCase):
    def evaluate(self, *, behind=2, state=None, comments=(), extra=None, runs=(bad_run,), files=None, policy=None, **pull):
        pull = {"mergeable": True, "mergeable_state": "blocked", "changed_files": 1, **pull}
        notes = list(comments)
        if state is not None:
            notes.append({"id": 9, "user": BOT, "body": f"{al.STATE_MARK}{al.dump_state(state)} -->"})
        data = {COMPARE: {"behind_by": behind}, **(extra or {})}
        if files:
            data[f"/repos/{REPO}/pulls/1/files"] = files
        _, fake, result = run(routes(pr(**pull), runs, [ai_ok, risk_ok], comments=notes, policy=policy, extra=data))
        return fake, result

    def state(self, fake):
        body = [b["body"] for _, _, b in fake.writes if b and str(b.get("body", "")).startswith(al.STATE_MARK)][-1]
        return json.loads(body[len(al.STATE_MARK):body.index(" -->")])

    def labels(self, fake):
        return [name for _, path, b in fake.writes if path.endswith("/labels") for name in b["labels"]]

    def test_behind_branch_with_failed_checks_is_updated_instead_of_sent_back(self):
        fake, result = self.evaluate()
        self.assertIn("updated branch", result)
        self.assertEqual(fake.writes.count(UPDATE), 1)
        self.assertNotIn("agent:needs-fix", self.labels(fake))
        # An open request for a fix does not prevent the update.
        fake, _ = self.evaluate(labels=[{"name": "agent:needs-fix"}])
        self.assertIn(UPDATE, fake.writes)

    def test_old_head_waits_for_the_update_but_not_forever(self):
        fake, _ = self.evaluate()
        state = self.state(fake)
        again, result = self.evaluate(state=state)
        self.assertEqual((result, again.writes), ("wait", []))
        state["refresh"]["at"] = (al.now() - al.timedelta(hours=1)).isoformat()
        again, result = self.evaluate(state=state)
        self.assertIn("needs fix", result)
        self.assertNotIn(UPDATE, again.writes)

    def test_same_failure_on_the_new_head_asks_for_a_fix(self):
        tried = self.state(self.evaluate()[0])["refresh"]["tried"]
        old = {"head": "9" * 40, "at": al.now().isoformat()}
        fake, result = self.evaluate(state={"refresh": {**old, "tried": tried}})
        self.assertIn("needs fix", result)
        self.assertNotIn(UPDATE, fake.writes)
        fake, _ = self.evaluate(state={"refresh": {**old, "tried": ["other"]}})
        self.assertIn(UPDATE, fake.writes)
        fake, _ = self.evaluate(state={"refresh": {**old, "tried": ["a", "b", "c"]}})
        self.assertNotIn(UPDATE, fake.writes)

    def test_no_update_when_it_cannot_help_or_could_do_harm(self):
        claim = {"id": 5, "user": {"login": "agentops-autofix[bot]", "type": "Bot"}, "body": '<!-- agentops-claim {"agent":"x"} -->'}
        template = {"context": "pr-template", "state": "failure", "description": "sections missing", "creator": GHA}
        for name, options in {
            "current": {"behind": 0},
            "conflict": {"mergeable": False, "mergeable_state": "dirty"},
            "unknown": {"mergeable": None},
            "approved": {"labels": [{"name": "owner-approved"}]},
            "with the owner": {"labels": [{"name": "needs-human"}]},
            "being fixed": {"comments": [claim]},
            "funds path": {"files": [{"filename": "src/orders/router.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"}]},
            "dependabot": {"user": {"login": "dependabot[bot]", "type": "Bot"}},
            "template": {"extra": {f"/repos/{REPO}/commits/{SHA}/statuses": [ai_ok, risk_ok, template]}},
        }.items():
            with self.subTest(name):
                self.assertNotIn(UPDATE, self.evaluate(**options)[0].writes)

    def test_generic_entry_file_does_not_stop_the_update(self):
        def changed(*names):
            return [{"filename": name, "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"} for name in names]

        def updated(names, policy):
            fake, _ = self.evaluate(files=changed(*names), changed_files=len(names), policy={"autoland": policy})
            return UPDATE in fake.writes

        entry = ("adapters/a/app/main.py", "docs/a.md")
        self.assertTrue(updated(entry, {"auto_pins": True}))
        self.assertTrue(updated(entry[:1], {"auto_pins": True}))
        self.assertTrue(updated(entry, {}))
        self.assertFalse(updated(entry, {"auto_pins": False}))
        self.assertFalse(updated(entry, {"auto_pins": True, "funds_path_repo": True}))
        self.assertFalse(updated((*entry, "src/orders/router.py"), {"auto_pins": True}))
        self.assertFalse(updated(("src/orders/main.py",), {"auto_pins": True}))
        self.assertFalse(updated(("app/domain/main.py",), {"auto_pins": True, "funds_paths": ["app/domain"]}))

    def test_refused_update_falls_back_to_a_fix(self):
        fake, result = self.evaluate(extra={("status", *UPDATE[:2]): 403})
        self.assertIn("needs fix", result)
        self.assertIn("agent:needs-fix", self.labels(fake))

    def test_green_checks_never_use_this_path(self):
        fake, _ = self.evaluate(runs=(ok_run,))
        self.assertNotIn("refresh", self.state(fake) if fake.writes else {})


if __name__ == "__main__":
    unittest.main()
