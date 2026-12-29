"""A pull request is judged only once GitHub lists all of its files (gates/pr_files.py)."""
import unittest

from gates.pr_files import EMPTY, INCOMPLETE, LIST_LIMIT, settled_files
from tests.test_autoland import REPO, SHA, Fake, ai_ok, al, ok_run, pr, risk_ok, routes

PULL, FILES = f"/repos/{REPO}/pulls/1", f"/repos/{REPO}/pulls/1/files"
FILE = {"filename": "src/app.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+x = 1\n"}


class Late(Fake):
    """A route given as a list of answers moves on by one with every read and stays at the last one."""

    def _get(self, path):
        found = super()._get(path)
        if isinstance(found, tuple):
            key = path if path in self.routes else path.split("?")[0]
            self.routes[key] = found[1:] if len(found) > 1 else found
            return found[0]
        return found


def evaluate(pulls, files):
    fake, slept = Late(routes(pulls[0], [ok_run], [ai_ok, risk_ok], extra={PULL: tuple(pulls), FILES: tuple(files)})), []
    coord = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_MERGEABLE_RETRY_DELAYS": "1,2",
                            "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                           token_fn=lambda role, owner: role if role == "coordinator" else None,
                           client=lambda tok: fake, out=lambda line: None, sleep_fn=slept.append)
    return coord.evaluate(REPO, 1), fake, slept


def cards(fake):
    return [w for w in fake.writes if w[1].endswith(("/comments", "/labels", "/assignees")) and "needs" in str(w[2])]


class SettledFilesTests(unittest.TestCase):
    def test_a_late_file_list_is_read_again_and_then_merged(self):
        for pulls, files in (([pr()], [[], [FILE]]), ([pr(changed_files=0), pr()], [[], [FILE]]),
                             ([pr(changed_files=2)], [[FILE], [FILE], [FILE, {**FILE, "filename": "src/b.py"}]])):
            with self.subTest(files=files):
                result, fake, slept = evaluate(pulls, files)
                self.assertTrue(result.startswith("merged"), result)
                self.assertEqual(cards(fake), [])
                self.assertIn(slept, ([1.0], [1.0, 2.0]))

    def test_without_files_nothing_is_decided_and_the_owner_is_not_asked(self):
        for pulls, files, why in (([pr(changed_files=0)], [[]], EMPTY), ([pr()], [[]], INCOMPLETE),
                                  ([pr(changed_files=3)], [[FILE]], INCOMPLETE)):
            with self.subTest(why=why):
                result, fake, slept = evaluate(pulls, files)
                self.assertEqual((result, cards(fake), slept), ("wait", [], [1.0, 2.0]))
                self.assertIn(why, str(fake.writes))
                self.assertFalse([w for w in fake.writes if w[1].endswith("/merge")])

    def test_a_new_commit_stops_the_reading(self):
        moved = pr(changed_files=1, head={"sha": "d" * 40, "ref": "feat/x", "repo": {"full_name": REPO}})
        result, fake, _ = evaluate([pr(), moved], [[]])
        self.assertEqual((result, cards(fake)), ("wait", []))
        self.assertIn("a new commit arrived", str(fake.writes))

    def test_a_list_that_can_never_be_complete_goes_on_to_the_rules(self):
        class Coord:
            mergeable_retry_delays, _sleep = (1.0,), staticmethod(self.fail)

        for count in (LIST_LIMIT + 1, None, True):
            pull = {"changed_files": count, "head": {"sha": SHA}}
            self.assertEqual(settled_files(Coord, Fake({FILES: [FILE]}), REPO, 1, pull), ([FILE], ""))


if __name__ == "__main__":
    unittest.main()
