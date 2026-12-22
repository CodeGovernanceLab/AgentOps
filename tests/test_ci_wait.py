"""Autoland's decision when a change gets no CI check at all."""

import json
import unittest

from tests.test_autoland import REPO, SHA, al, pr, receipt, routes, run


class NoChecksTests(unittest.TestCase):
    def silent_pr(self, *, waited_minutes, approved=False, runs=(), rules=()):
        """A docs-only change that no workflow path filter matches."""
        since = al.iso(al.now() - al.timedelta(minutes=waited_minutes))
        state = {"id": 42, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                 "body": f"{al.STATE_MARK}{json.dumps({'ci_waiting_head': SHA, 'ci_waiting_since': since})} -->\nx"}
        extra = {f"/repos/{REPO}/rules/branches/main": list(rules), f"/repos/{REPO}/issues/1/timeline": [
            {"event": "committed", "sha": SHA},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
        ]}
        labels = [{"name": "owner-approved"}] if approved else []
        _, fake, res = run(routes(pr(labels=labels, mergeable_state="clean"), list(runs), [],
                                  comments=[receipt(), state], extra=extra))
        return res, any(w[1].endswith("/merge") for w in fake.writes), json.dumps(fake.writes)

    def test_no_checks_waits_only_for_the_grace_period(self):
        res, merged, writes = self.silent_pr(waited_minutes=5, approved=True)
        self.assertEqual((res, merged), ("wait", False))
        self.assertNotIn("Owner Decision Card", writes)

    def test_no_checks_asks_the_owner_and_never_merges_alone(self):
        res, merged, writes = self.silent_pr(waited_minutes=11)
        self.assertIn("needs human", res)
        self.assertFalse(merged)
        self.assertIn("no CI check runs for the files in this change", writes)

    def test_no_checks_merges_once_the_owner_approved_this_head(self):
        _, merged, _ = self.silent_pr(waited_minutes=11, approved=True)
        self.assertTrue(merged)

    def test_missing_required_or_running_checks_still_wait_despite_approval(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "unit"}]}}]
        running = {"id": 1, "name": "unit", "status": "in_progress", "conclusion": None}
        for case in ({"rules": rules}, {"runs": [running]}):
            with self.subTest(case=case):
                res, merged, writes = self.silent_pr(waited_minutes=11, approved=True, **case)
                self.assertEqual((res, merged), ("wait", False))
                self.assertNotIn("Owner Decision Card", writes)


if __name__ == "__main__":
    unittest.main()
