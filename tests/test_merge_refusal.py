"""The mark that lets the router offer the Owner a review (gates/merge_refusal.py)."""
import json
import unittest

from tests.test_autoland import SHA, ok_run, pr, risk_ok, routes, run


def saved(fake):
    return json.dumps(fake.writes).replace('\\"', '"')


class MergeRefusal(unittest.TestCase):
    def refused(self, status):
        r = routes(pr(), [ok_run], [risk_ok])
        r["merge_status"] = status
        return run(r)

    def test_every_refusal_marks_the_head(self):
        for status, result in ((405, "wait"), (403, "merge refused"), (409, "merge refused")):
            with self.subTest(status):
                _, fake, res = self.refused(status)
                self.assertIn(result, res)
                self.assertIn(f'"merge_refused_head": "{SHA}"', saved(fake))

    def test_a_merge_leaves_no_mark(self):
        _, fake, res = run(routes(pr(), [ok_run], [risk_ok]))
        self.assertTrue(res.startswith("merged"))
        self.assertNotIn("merge_refused_head", saved(fake))


if __name__ == "__main__":
    unittest.main()
