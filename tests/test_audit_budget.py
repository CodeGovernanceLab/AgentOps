import unittest

from gates.audit_budget import answer_lines, within_budget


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


class AnswerLineTests(unittest.TestCase):
    def test_unusable_answers_are_visible(self):
        def result(*statuses, errors=()):
            return {"consensus_report": {"reviews": {str(i): {"status": s} for i, s in enumerate(statuses)}}, "audit_errors": list(errors)}

        self.assertEqual(answer_lines([result("completed", "completed")]), ["- Usable model answers: **2 of 2**"])
        lines = answer_lines([result("completed", "invalid_output", errors=["openai:x: invalid_output"]),
                              result("error", "invalid_output", errors=["openai:x: invalid_output", "anthropic:y: TimeoutError"])])
        self.assertEqual(lines[0], "- Usable model answers: **1 of 4**")
        self.assertEqual(len(lines), 3)
        self.assertIn("none, rule check only", answer_lines([result()])[0])


if __name__ == "__main__":
    unittest.main()
