"""Offline tests for gates/check_speed.py."""
import datetime as dt
import subprocess
import unittest

from gates.check_speed import read_speed, speed_lines

NOW = dt.datetime(2026, 12, 14, 1, 0, tzinfo=dt.timezone.utc)


def at(minute):
    return f"2026-12-10T{minute // 60:02d}:{minute % 60:02d}:00Z"


def run(number, minutes, event="pull_request", conclusion="success"):
    return {"id": number, "workflow_id": 1, "event": event, "conclusion": conclusion,
            "run_started_at": at(0), "updated_at": at(minutes)}


def job(name, waited, took, conclusion="success"):
    return {"name": name, "conclusion": conclusion, "created_at": at(0), "started_at": at(waited),
            "completed_at": at(waited + took)}


def read(repos):
    """`repos`: name -> list of (run, jobs), or None for a repository that cannot be read."""
    asked = []

    def get(_owner, path):
        name, rest = path.split("/repos/acme/")[1].split("/actions/runs", 1)
        if repos[name] is None:
            raise OSError("no access")
        if rest.startswith("?"):
            return {"workflow_runs": [r for r, _ in repos[name]]}
        number = int(rest.split("/")[1])
        asked.append(number)
        return {"jobs": next(jobs for r, jobs in repos[name] if r["id"] == number)}

    pages = lambda owner, path, key: [{"full_name": f"acme/{name}"} for name in repos] + [{"full_name": "acme/old", "archived": True}]
    return read_speed(["acme"], pages, get, NOW), asked


class CheckSpeedTests(unittest.TestCase):
    def test_fast_checks_say_nothing_and_cost_one_request(self):
        (results, unread), asked = read({"app": [(run(1, 4), []), (run(2, 5), [])]})
        self.assertEqual((speed_lines(results, unread, zh=True), asked), ([], []))

    def test_slow_checks_and_long_waits_are_named(self):
        (results, unread), _ = read({
            "app": [(run(1, 9), [job("tests", 0, 8), job("lint", 0, 1)]), (run(2, 3), [])],
            "web": [(run(3, 20), [job("build", 12, 2)]), (run(4, 40), [job("build", 31, 2)])],
        })
        self.assertEqual(speed_lines(results, unread, zh=True), [
            "检查超过 5 分钟：1 项", "· app：tests，约 8 分钟", "排队超过 10 分钟：", "· web：2 次，最长 31 分钟"])

    def test_one_slow_run_among_many_is_not_a_slow_check(self):
        (results, _), _ = read({"app": [(run(1, 9), [job("tests", 0, 8)])] + [(run(n, 2), []) for n in (2, 3)]})
        self.assertEqual(speed_lines(results, 0, zh=False), [])

    def test_cancelled_and_other_runs_do_not_count(self):
        (_, _), asked = read({"app": [(run(1, 90, conclusion="cancelled"), []), (run(2, 90, event="schedule"), [])]})
        self.assertEqual(asked, [])

    def test_an_unreadable_repository_is_mentioned(self):
        (results, unread), _ = read({"app": None, "web": []})
        self.assertEqual(speed_lines(results, unread, zh=True), ["检查速度：1 个仓库或组织没有读到"])

    def test_a_failed_sign_in_does_not_stop_the_report(self):
        def pages(*_):
            raise subprocess.CalledProcessError(1, "agentops-token")
        self.assertEqual(read_speed(["acme"], pages, None, NOW), ([], 1))


if __name__ == "__main__":
    unittest.main()
