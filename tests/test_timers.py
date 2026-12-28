import base64
import datetime as dt
import importlib.machinery
import importlib.util
import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from gates.timers import run_timers

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("agentops_health_timers", str(ROOT / "bin" / "agentops-health"))
spec = importlib.util.spec_from_loader(loader.name, loader)
health = importlib.util.module_from_spec(spec)
loader.exec_module(health)

NOW = dt.datetime(2026, 12, 28, 6, 7, tzinfo=dt.timezone.utc)
TIMER = {"every_minutes": 120, "inputs": {"dry_run": "false"}}


def overrides(timer=TIMER, repo="acme/app", workflow="guard.yml"):
    return {repo: {"timers": {workflow: timer}}, "acme/other": {"ops_dispatch": ["x.yml"]}}


class FakeGitHub:
    def __init__(self, minutes_ago=None, state="active", error=None):
        self.minutes_ago, self.state, self.error, self.started = minutes_ago, state, error, []

    def __call__(self, method, path, body=None):
        if self.error:
            raise self.error
        if method == "POST":
            self.started.append((path, body))
            return {}
        if "/runs?" in path:
            assert "branch=trunk" in path
            if self.minutes_ago is None:
                return {"workflow_runs": []}
            created = NOW - dt.timedelta(minutes=self.minutes_ago)
            return {"workflow_runs": [{"created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ")}]}
        return {"state": self.state} if "/workflows/" in path else {"default_branch": "trunk"}


class TimerTests(unittest.TestCase):
    def run_one(self, github, config=None):
        return run_timers(overrides() if config is None else config, ["Acme"], lambda owner: github, now=NOW)

    def test_overdue_or_never_run_workflow_starts_with_its_inputs(self):
        for minutes in (None, 111, 400):
            github = FakeGitHub(minutes)
            self.assertEqual(self.run_one(github), (1, []))
            self.assertEqual(github.started, [("/repos/acme/app/actions/workflows/guard.yml/dispatches",
                                               {"ref": "trunk", "inputs": {"dry_run": "false"}})])

    def test_recent_or_disabled_workflow_is_left_alone(self):
        for github in (FakeGitHub(5), FakeGitHub(109), FakeGitHub(400, state="disabled_manually")):
            self.assertEqual(self.run_one(github), (0, []))
            self.assertEqual(github.started, [])

    def test_invalid_entries_never_reach_github(self):
        bad = [overrides(t) for t in ({}, {"every_minutes": 5}, {"every_minutes": True}, {"every_minutes": "120"},
                                      {"every_minutes": 120, "ref": "x"}, {"every_minutes": 120, "inputs": {"a": True}})]
        bad += [overrides(workflow="../x.yml"), overrides(repo="stranger/app")]
        for config in bad:
            github = FakeGitHub(error=AssertionError("must not be called"))
            self.assertEqual(self.run_one(github, config), (0, ["timer 1: invalid entry"]))

    def test_one_failure_does_not_stop_the_others_or_name_the_repository(self):
        good = FakeGitHub()
        error = urllib.error.HTTPError("https://api.github.com/repos/acme/app", 422, "x", {}, None)
        clients = {"acme": FakeGitHub(error=error), "beta": good}
        config = {**overrides(), "beta/app": {"timers": {"watch.yml": TIMER}}}
        started, problems = run_timers(config, ["acme", "beta"], clients.get, now=NOW)
        self.assertEqual((started, problems), (1, ["timer 1: HTTPError 422"]))
        self.assertEqual(len(good.started), 1)


class HealthTimerTests(unittest.TestCase):
    def run_health(self, env, content=None):
        calls, roles = [], []

        def token(owner, role="coordinator"):
            roles.append((owner, role))
            return role

        def request(tok, method, path, body=None):
            calls.append((tok, method, path))
            if "/contents/" in path:
                return {"content": base64.b64encode((content or json.dumps(overrides())).encode()).decode()}
            return FakeGitHub()(method, path, body)

        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out):
            code = health.start_due_workflows(["acme"], request_fn=request, token_fn=token)
        return code, out.getvalue(), calls

    def test_without_an_overrides_repository_nothing_happens(self):
        self.assertEqual(self.run_health({}), (0, "", []))

    def test_overrides_are_read_as_coordinator_and_workflows_started_as_ci(self):
        code, out, calls = self.run_health({"AGENTOPS_POLICY_OVERRIDES_REPO": "acme/records"})
        self.assertEqual((code, out), (0, "Workflow timers: 1 started, 0 failed\n"))
        self.assertEqual(calls[0], ("coordinator", "GET", "/repos/acme/records/contents/autoland/policy-overrides.json"))
        self.assertEqual({c[0] for c in calls[1:]}, {"ci"})
        self.assertEqual(calls[-1][1], "POST")

    def test_unreadable_overrides_fail_the_check(self):
        code, out, _ = self.run_health({"AGENTOPS_POLICY_OVERRIDES_REPO": "acme/records"}, content="{")
        self.assertEqual(code, 1)
        self.assertNotIn("acme", out)


if __name__ == "__main__":
    unittest.main()
