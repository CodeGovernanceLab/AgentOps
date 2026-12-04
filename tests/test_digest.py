import datetime as dt
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("agentops_digest", str(ROOT / "bin" / "agentops-digest"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
digest = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(digest)


class DigestTests(unittest.TestCase):
    def test_classify_and_format_exceptions(self):
        now = dt.datetime(2026, 12, 5, 1, 0, tzinfo=dt.timezone.utc)
        prs = [
            {
                "repo": "Org/RepoA",
                "number": 10,
                "state": "open",
                "draft": False,
                "title": "Deploy worker change",
                "html_url": "https://github.com/Org/RepoA/pull/10",
                "labels": [{"name": "needs-human"}],
                "updated_at": "2026-12-05T00:30:00Z",
            },
            {
                "repo": "Org/RepoB",
                "number": 20,
                "state": "open",
                "draft": False,
                "title": "Stuck refactor",
                "html_url": "https://github.com/Org/RepoB/pull/20",
                "labels": [{"name": "agent:needs-fix"}],
                "updated_at": "2026-12-03T12:00:00Z",
            },
            {
                "repo": "Org/RepoC",
                "number": 30,
                "state": "open",
                "draft": False,
                "title": "Fresh PR",
                "html_url": "https://github.com/Org/RepoC/pull/30",
                "labels": [],
                "updated_at": "2026-12-04T20:00:00Z",
            },
            {
                "repo": "Org/RepoD",
                "number": 40,
                "state": "open",
                "draft": True,
                "title": "Old draft ignored",
                "html_url": "https://github.com/Org/RepoD/pull/40",
                "labels": [],
                "updated_at": "2026-12-01T00:00:00Z",
            },
        ]
        needs_human, stalled = digest.classify_prs(prs, now=now, stalled_hours=24)
        self.assertEqual([p["number"] for p in needs_human], [10])
        self.assertEqual([p["number"] for p in stalled], [20])
        md = digest.format_digest(needs_human, stalled, stalled_hours=24)
        self.assertIn("Needs Human (1)", md)
        self.assertIn("Stalled >24h (1)", md)
        self.assertIn("Org/RepoA#10", md)
        self.assertIn("Org/RepoB#20", md)
        self.assertNotIn("Org/RepoC#30", md)

    def test_empty_digest_is_silent(self):
        self.assertEqual(digest.format_digest([], []), "")


if __name__ == "__main__":
    unittest.main()
