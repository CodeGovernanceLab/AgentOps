"""Severe findings on merged pull requests get one bounded repair attempt a week."""
import subprocess
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gates import weekly_fix as wf

REPO = "acme/app"
NOW = datetime(2027, 1, 4, 6, tzinfo=timezone.utc)
SCHEDULED = {"GITHUB_EVENT_NAME": "schedule"}
BRANCH = "chore/weekly-cleanup-2027-01-04"


def comment(cid, path="src/a.py", severity="P1", pr=7, **over):
    return {"id": cid, "path": path, "line": 3, "html_url": f"https://example.test/{cid}",
            "user": {"login": "codex-reviewer[bot]", "type": "Bot"}, "reactions": {"eyes": 0, "-1": 0},
            "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/{pr}",
            "body": f"![{severity} Badge](x) finding {cid}", **over}


class FakeGitHub:
    def __init__(self, comments, *, reaction_status=201, issue_status=201, pulls=(), head="feat/x", private=False):
        self.private = private
        self.writes, self.reaction_status, self.issue_status, self.issues = [], reaction_status, issue_status, []
        self.routes = {
            f"/repos/{REPO}/pulls/7": {"merged_at": "2027-01-01T00:00:00Z", "base": {"ref": "main"}, "head": {"ref": head}},
            f"/repos/{REPO}/pulls/8": {"merged_at": None, "base": {"ref": "main"}, "head": {"ref": "feat/y"}},
            f"/repos/{REPO}/commits/main": {"sha": "SHA"},
            f"/repos/{REPO}/pulls?state=all&sort=created&direction=desc&per_page=100": list(pulls),
        }
        self.comments = comments

    def get(self, path):
        return self.routes.get(path)

    def pages(self, path, key=None):
        if path == "/installation/repositories":
            return [{"full_name": REPO, "default_branch": "main", "private": self.private},
                    {"full_name": "acme/old", "default_branch": "main", "archived": True}]
        if "/pulls/comments?" in path:
            return self.comments
        return self.issues

    def call(self, method, path, body=None):
        self.writes.append((method, path, body))
        if path.endswith("/reactions"):
            return self.reaction_status, {"id": 55}
        if path.endswith("/issues"):
            return self.issue_status, None
        return 201, {"number": 40}

    def sent(self, method, end):
        return [body for m, p, body in self.writes if m == method and p.endswith(end)]


class WeeklyFixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.origin, self.tree = Path(tmp.name) / "origin.git", Path(tmp.name) / "tree"
        self.git("init", "-q", "--bare", str(self.origin), cwd=tmp.name)
        self.git("clone", "-q", str(self.origin), str(self.tree), cwd=tmp.name)
        (self.tree / "src").mkdir()
        (self.tree / "src/a.py").write_text("x = 1\n")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "init")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.lines, self.prompts = [], []

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.tree, capture_output=True, text=True, check=True).stdout

    def worker(self, gh, edit=lambda tree: None, *, returncode=0, stderr="", dry=False):
        gh.routes[f"/repos/{REPO}/commits/main"] = {"sha": self.sha}

        def run_cmd(cmd, **kw):
            if cmd[0] == "git":
                return subprocess.run(cmd, **kw)
            self.prompts.append(kw["input"])
            edit(self.tree)
            return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)

        return types.SimpleNamespace(
            owners=["acme"], api=lambda owner: gh, reviewers={"codex-reviewer"}, runner="agent run", timeout=60, dry=dry,
            autofix="agentops-autofix", out=self.lines.append, run_cmd=run_cmd,
            _prepare_worktree=lambda repo, ref, sha, branch: (self.tree, self.tree), _cleanup_worktree=lambda *a: None)

    def run_week(self, gh, edit=lambda tree: None, **kw):
        wf.run(self.worker(gh, edit, **kw), env=SCHEDULED, now=NOW)

    def test_only_open_severe_findings_on_merged_pull_requests_count(self):
        skipped = [
            comment(2, severity="P2"), comment(3, line=None), comment(4, pr=8), comment(5, in_reply_to_id=1),
            comment(6, reactions={"eyes": 1}), comment(7, reactions={"-1": 1}),
            comment(8, user={"login": "codex-reviewer", "type": "User"}),
        ]
        found = wf.collect(FakeGitHub([comment(9), comment(1), *skipped, comment(10, severity="P0")]),
                           REPO, "main", {"codex-reviewer"}, NOW)
        self.assertEqual([f["id"] for f in found], [10, 1, 9])

    def test_one_small_pull_request_with_the_attempt_recorded_first(self):
        gh = FakeGitHub([comment(1), comment(2)])
        self.run_week(gh, lambda tree: (tree / "src/a.py").write_text("x = 2\n"))
        self.assertEqual([w[1].split("/")[-2] for w in gh.writes[:2]], ["1", "2"])
        pull, = gh.sent("POST", "/pulls")
        self.assertEqual((pull["head"], pull["base"]), (BRANCH, "main"))
        self.assertIn("## How verified", pull["body"])
        self.assertEqual(gh.sent("POST", "/issues/40/labels"), [{"labels": ["batch-hygiene"]}])
        self.assertIn("x = 2", self.git("show", f"origin/{BRANCH}:src/a.py"))
        self.assertIn("untrusted reviewer text", self.prompts[0])
        self.assertEqual(gh.sent("POST", "/issues"), [])

    def test_a_change_outside_the_limits_is_handed_over_and_not_pushed(self):
        def big(tree):
            (tree / "src/a.py").write_text("y\n" * 300)

        def workflow(tree):
            (tree / ".github").mkdir()
            (tree / ".github/x.yml").write_text("a: 1\n")

        for edit, why in ((big, "too large"), (workflow, ".github/x.yml"), (lambda t: (t / "src/a.py").unlink(), "deletes")):
            with self.subTest(why=why):
                self.git("reset", "-q", "--hard", self.sha)
                gh = FakeGitHub([comment(1)])
                self.run_week(gh, edit)
                self.assertEqual(gh.sent("POST", "/pulls"), [])
                issue, = gh.sent("POST", "/issues")
                self.assertIn(why, issue["body"])
                self.assertEqual(issue["labels"], ["needs-human"])
        self.assertNotIn("weekly-cleanup", self.git("ls-remote", "origin"))

    def test_paths_an_unattended_agent_must_not_change(self):
        for path in (".github/workflows/ci.yml", "AGENTS.md", "gates/daily.py", "pyproject.toml", "web/package-lock.json",
                     "src/quant_platform_kit/risk/limits.py", "data/x.csv"):
            self.assertTrue(wf.off_limits(path), path)
        for path in ("src/a.py", "docs/readme.md", "tests/test_a.py"):
            self.assertFalse(wf.off_limits(path), path)

    def test_reserved_findings_never_reach_the_agent(self):
        for gh in (FakeGitHub([comment(1, path=".github/workflows/ci.yml")]), FakeGitHub([comment(1)], head=BRANCH)):
            self.run_week(gh)
            self.assertEqual(len(gh.sent("POST", "/issues")), 1)
        self.assertEqual(self.prompts, [])

    def test_no_supply_releases_the_attempt_but_a_real_failure_does_not(self):
        gh = FakeGitHub([comment(1)])
        self.run_week(gh, returncode=1, stderr="429 quota exceeded")
        self.assertEqual(len(gh.sent("DELETE", "/reactions/55")), 1)
        self.assertEqual(gh.sent("POST", "/issues"), [])
        gh = FakeGitHub([comment(1)])
        self.run_week(gh, returncode=1, stderr="crash")
        self.assertEqual(gh.sent("DELETE", "/reactions/55"), [])
        self.assertEqual(len(gh.sent("POST", "/issues")), 1)

    def test_a_finding_that_no_longer_holds_ends_quietly(self):
        gh = FakeGitHub([comment(1)])
        self.run_week(gh)
        self.assertEqual([gh.sent("POST", "/pulls"), gh.sent("POST", "/issues")], [[], []])
        self.assertIn("nothing to change", self.lines[-1])

    def test_nothing_runs_without_write_access(self):
        self.run_week(FakeGitHub([comment(1)], reaction_status=403))
        self.assertEqual(self.prompts, [])

    def test_one_repair_pull_request_a_week_even_after_it_merged(self):
        def pull(created, login="agentops-autofix[bot]"):
            return {"created_at": created, "state": "closed", "user": {"login": login, "type": "Bot"}, "head": {"ref": BRANCH}}

        self.run_week(FakeGitHub([comment(1)], pulls=[pull("2027-01-01T00:00:00Z")]))
        self.assertEqual(self.prompts, [])
        self.run_week(FakeGitHub([comment(1)], pulls=[pull("2026-12-20T00:00:00Z"), pull("2027-01-03T00:00:00Z", "x[bot]")]))
        self.assertEqual(len(self.prompts), 1)

    def test_a_hand_over_that_was_not_delivered_releases_the_findings(self):
        for path, returncode in ((".github/x.yml", 0), ("src/a.py", 1)):
            gh = FakeGitHub([comment(1, path=path)], issue_status=503)
            self.run_week(gh, returncode=returncode, stderr="crash")
            self.assertEqual(len(gh.sent("DELETE", "/reactions/55")), 1)

    def test_runs_on_the_schedule_only_and_a_dry_run_only_reports(self):
        gh = FakeGitHub([comment(1)])
        wf.run(self.worker(gh), env={"GITHUB_EVENT_NAME": "repository_dispatch"}, now=NOW)
        self.assertEqual((self.lines, gh.writes), ([], []))
        wf.run(self.worker(gh, dry=True), env={}, now=NOW)
        self.assertEqual((len(self.lines), gh.writes), (1, []))

    def test_the_worker_skips_it_after_a_repair_used_the_poll(self):
        from unittest import mock

        from test_fix_worker import fw
        with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "a@b"}), \
                mock.patch.object(fw, "paused_notice", return_value=("", False)), mock.patch.object(fw.weekly_fix, "run") as weekly:
            for outcome, calls in (("error", 0), ("acted", 0), ("timeout", 0), ("skipped", 1)):
                with mock.patch.object(fw.FixWorker, "run_once", return_value=[(outcome, "x")]):
                    fw.main([])
                self.assertEqual(weekly.call_count, calls, outcome)

    def test_the_public_log_does_not_name_a_private_repository(self):
        for dry in (True, False):
            self.run_week(FakeGitHub([comment(1, path="src/secret_name.py")], private=True), dry=dry)
        self.assertEqual(len(self.lines), 2)
        for line in self.lines:
            self.assertIn("a private repository", line)
            self.assertNotIn(REPO, line)

    def test_autoland_accepts_the_app_only_on_its_weekly_branches(self):
        coordinator = types.SimpleNamespace(autofix="agentops-autofix", coordinator="cgl-agent-coordinator", is_author=lambda user: False)

        def pull(login="agentops-autofix[bot]", kind="Bot", ref=BRANCH, source=REPO):
            return {"user": {"login": login, "type": kind}, "head": {"ref": ref, "repo": {"full_name": source}},
                    "base": {"repo": {"full_name": REPO}}}

        self.assertTrue(wf.accepts_author(coordinator, pull()))
        for other in (pull(login="someone"), pull(kind="User"), pull(ref="feat/x"), pull(source="fork/app")):
            self.assertFalse(wf.accepts_author(coordinator, other))
        revert = {"login": "cgl-agent-coordinator[bot]", "ref": "revert-7-feat/x"}
        self.assertTrue(wf.accepts_author(coordinator, pull(**revert)))
        for change in ({"ref": "feat/x"}, {"source": "fork/app"}, {"kind": "User"}, {"login": "agentops-autofix[bot]"}):
            self.assertFalse(wf.accepts_author(coordinator, pull(**{**revert, **change})))


if __name__ == "__main__":
    unittest.main()
