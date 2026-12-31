"""Offline tests for gates/ai_allowance.py."""
import unittest

from gates.ai_allowance import ISSUE_TITLE, STATE_AUTHOR, SentWarnings, run


def usage(**costs):
    return {"callers": [{"caller": name, "month_cost_usd": cost, "month_limit_usd": 5} for name, cost in costs.items()]}


class FakeGitHub:
    def __init__(self, issues=()):
        self.issues = list(issues)

    def __call__(self, method, path, body=None):
        if method == "GET":
            return self.issues
        if method == "POST":
            self.issues.append({"number": len(self.issues) + 1, "user": {"login": STATE_AUTHOR}, **body})
            return self.issues[-1]
        self.issues[int(path.rsplit("/", 1)[1]) - 1].update(body)
        return {}


class AllowanceTests(unittest.TestCase):
    def setUp(self):
        self.github, self.texts, self.telegram_up = FakeGitHub(), [], True

    def send(self, text):
        if self.telegram_up:
            self.texts.append(text)
        return self.telegram_up

    def check(self, answer, month="2026-12"):
        self.texts.clear()
        store = SentWarnings(self.github, "acme/ops", month)
        return run(answer, store, self.send, key="secret", zh=True)

    def test_one_message_per_level_and_month(self):
        self.assertEqual(self.check(usage(bot=3.99)), (0, 0))
        self.assertEqual(self.github.issues, [])
        self.assertEqual(self.check(usage(bot=4)), (1, 0))
        self.assertIn("AI 额度快用完 · bot", self.texts[0])
        self.assertIn("80%（$4.00 / $5.00）", self.texts[0])
        self.assertEqual(self.check(usage(bot=4.5)), (0, 0))
        self.assertEqual(self.check(usage(bot=4.8)), (1, 0))
        self.assertEqual(self.check(usage(bot=5)), (0, 0))
        self.assertEqual(self.check(usage(bot=4.1), month="2027-01"), (1, 0))
        self.assertEqual(len(self.github.issues), 1)

    def test_the_public_issue_names_no_caller(self):
        self.check(usage(privatebot=5))
        self.assertNotIn("privatebot", self.github.issues[0]["body"])

    def test_an_unsent_warning_is_tried_again(self):
        self.telegram_up = False
        self.assertEqual(self.check(usage(a=5, b=1)), (0, 1))
        self.telegram_up = True
        self.assertEqual(self.check(usage(a=5, b=1)), (1, 0))

    def test_an_issue_of_somebody_else_cannot_silence_a_warning(self):
        self.check(usage(bot=5))
        stolen = {**self.github.issues[0], "user": {"login": "mallory"}}
        self.github = FakeGitHub([stolen])
        self.assertEqual(stolen["title"], ISSUE_TITLE)
        self.assertEqual(self.check(usage(bot=5)), (1, 0))

    def test_no_limit_is_silent_and_missing_numbers_are_an_error(self):
        self.assertEqual(self.check({"callers": [{"caller": "r", "month_cost_usd": 0, "month_limit_usd": 0}]}), (0, 0))
        with self.assertRaises(KeyError):
            self.check({"callers": [{"caller": "old-gateway"}]})


if __name__ == "__main__":
    unittest.main()
