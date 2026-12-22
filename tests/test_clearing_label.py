"""A new push must not leave Autoland waiting on an approval label from the old head."""
import json
import unittest

from test_autoland import GHA, REPO, SHA, ai_ok, al, ok_run, pr, receipt, routes, run

LABELS = f"/repos/{REPO}/issues/1/labels"
NEED = {"context": "risk-gate", "state": "failure", "creator": GHA,
        "description": "R2: needs owner-approved or agent-approved"}


def evaluate(statuses, state=None, extra=None):
    comments = [receipt()]
    if state is not None:
        comments.append({"id": 5, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                         "body": f"{al.STATE_MARK}{json.dumps(state)} -->\nx"})
    pull = pr(labels=[{"name": "agent-approved"}])
    _, fake, result = run(routes(pull, [ok_run], statuses, comments=comments, extra=extra),
                          cfg={"AGENTOPS_COORDINATOR_LOGIN": "cgl-agent-coordinator"})
    return result, [w for w in fake.writes if w[1].startswith(LABELS) and w[0] in ("POST", "DELETE")], fake


class ClearingLabelTests(unittest.TestCase):
    def test_a_label_from_an_older_head_is_renewed_once(self):
        result, writes, fake = evaluate([ai_ok, NEED])
        self.assertEqual(result, "labeled agent-approved")
        self.assertEqual(writes, [("DELETE", LABELS + "/agent-approved", None),
                                  ("POST", LABELS, {"labels": ["agent-approved"]})])
        self.assertTrue(any(SHA in str(body) and "label_renewed_head" in str(body) for _, _, body in fake.writes))
        result, writes, _ = evaluate([ai_ok, NEED], state={"label_renewed_head": SHA})
        self.assertEqual((result, writes), ("wait", []))

    def test_a_failed_renewal_is_not_recorded(self):
        for method, path in (("DELETE", LABELS + "/agent-approved"), ("POST", LABELS)):
            result, _, fake = evaluate([ai_ok, NEED], extra={("status", method, path): 503})
            self.assertEqual(result, "wait")
            self.assertFalse(any("label_renewed_head" in str(body) for _, _, body in fake.writes))

    def test_a_label_recorded_for_this_head_is_left_alone(self):
        recorded = {"context": "clearing-label", "state": "success", "creator": GHA, "description": "x"}
        self.assertEqual(evaluate([ai_ok, recorded, NEED])[1], [])

    def test_a_label_does_not_renew_when_the_owner_must_decide(self):
        _, writes, _ = evaluate([ai_ok, dict(NEED, description="R3: needs owner-approved")])
        self.assertNotIn(("POST", LABELS, {"labels": ["agent-approved"]}), writes)


if __name__ == "__main__":
    unittest.main()
