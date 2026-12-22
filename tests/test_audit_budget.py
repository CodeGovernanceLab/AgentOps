import unittest

from gates.audit_budget import within_budget


class AuditBudgetTests(unittest.TestCase):
    def run_with(self, times):
        notes = []
        ticks = iter(times)
        return list(within_budget(["a", "b", "c"], seconds=10, clock=lambda: next(ticks), out=notes.append)), notes

    def test_stops_early_and_reports_what_was_left_out(self):
        done, notes = self.run_with([0, 0, 4, 10])
        self.assertEqual(done, ["a", "b"])
        self.assertIn("1 of 3 sampled", notes[0])

    def test_a_fast_audit_covers_the_whole_sample(self):
        self.assertEqual(self.run_with([0, 0, 4, 9]), (["a", "b", "c"], []))


if __name__ == "__main__":
    unittest.main()
