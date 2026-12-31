import unittest

from gates.dependabot_guard import find_dependabot_rebase_rejection


class DependabotGuardTests(unittest.TestCase):
    def test_detects_dependabot_push_access_rejection(self):
        comments = [
            {"user": {"login": "agentops-coordinator[bot]"}, "body": "@dependabot rebase", "created_at": "2026-12-13T01:00:00Z"},
            {"user": {"login": "dependabot[bot]"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T01:00:05Z"},
        ]
        reason = find_dependabot_rebase_rejection(comments)
        self.assertIn("only users with push access", reason)

    def test_ignores_non_dependabot_comments_and_respects_since(self):
        comments = [
            {"user": {"login": "random-user"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T02:00:00Z"},
            {"user": {"login": "dependabot[bot]"}, "body": "Sorry, only users with push access can use that command.", "created_at": "2026-12-13T01:00:00Z"},
        ]
        self.assertEqual(find_dependabot_rebase_rejection(comments, since="2026-12-13T01:30:00Z"), "")


if __name__ == "__main__":
    unittest.main()
