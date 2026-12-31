"""One copied block a week is handed to the agent, and only a real clean-up becomes a pull request."""
import base64
import json
import subprocess
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gates import structure_cleanup as sc
from gates import weekly_fix as wf

REPO = "acme/app"
NOW = datetime(2027, 1, 6, 6, tzinfo=timezone.utc)
ENV = {"GITHUB_EVENT_NAME": "schedule", "AGENTOPS_COPY_RATCHET_DIR": "/pinned"}
BOT = {"login": "agentops-autofix[bot]", "type": "Bot"}
BLOCK = "".join(f"total_{n} = compute_value(source_{n}, factor_{n})\n" for n in range(12))
RATCHET = types.SimpleNamespace(
    CODE_EXTS={".py"}, is_ignored_path=lambda rel: "vendor/" in rel, is_test_path=lambda rel: rel.startswith("tests/"),
    meaningful_lines=lambda text: [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if line.strip()])


class FakeGitHub:
    def __init__(self, sha, *, wanted=True, notes=None, private=False, status=201):
        self.sha, self.private, self.status, self.writes = sha, private, status, []
        self.policy = {"content": base64.b64encode(json.dumps({"weekly_cleanup": wanted}).encode()).decode()}
        self.notes = notes

    def get(self, path):
        if path.endswith("/commits/main"):
            return {"sha": self.sha}
        return self.policy if "/contents/.github/governance/autoland.json" in path else None

    def pages(self, path, key=None):
        if path == "/installation/repositories":
            return [{"full_name": REPO, "default_branch": "main", "private": self.private}]
        if path.endswith("/issues/3/comments"):
            return self.notes
        return [{"number": 3, "title": sc.LOG_TITLE, "user": BOT}] if self.notes is not None else []

    def call(self, method, path, body=None):
        self.writes.append((method, path, body))
        return self.status, {"number": 40, "id": 77}

    def sent(self, method, end):
        return [body for m, p, body in self.writes if m == method and p.endswith(end)]


def note(key, created, user=BOT):
    return {"body": f"<!-- cleanup {key} -->", "created_at": created, "user": user}


class StructureCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.origin, self.tree = Path(tmp.name) / "origin.git", Path(tmp.name) / "tree"
        self.git("init", "-q", "--bare", str(self.origin), cwd=tmp.name)
        self.git("clone", "-q", str(self.origin), str(self.tree), cwd=tmp.name)
        for name in ("a.py", "b.py"):
            (self.tree / name).write_text(BLOCK + f"end_{name[0]} = 1\n")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "init")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.key = sc.find_copies(sc.read_tree(RATCHET, self.tree))[0].key
        self.lines, self.prompts = [], []
        patcher = mock.patch.object(sc, "_ratchet", lambda folder: RATCHET)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.tree, capture_output=True, text=True, check=True).stdout

    def share(self, tree):
        (tree / "shared.py").write_text(BLOCK)
        for name in ("a.py", "b.py"):
            (tree / name).write_text(f"import shared\nend_{name[0]} = 1\n")

    def run_week(self, gh, edit=lambda tree: None, *, returncode=0, stderr="", env=ENV):
        def run_cmd(cmd, **kw):
            if cmd[0] == "git":
                return subprocess.run(cmd, **kw)
            self.prompts.append(kw["input"])
            edit(self.tree)
            return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)

        worker = types.SimpleNamespace(
            owners=["acme"], api=lambda owner: gh, runner="agent run", timeout=60, dry=False, autofix="agentops-autofix",
            out=self.lines.append, run_cmd=run_cmd,
            _prepare_worktree=lambda repo, ref, sha, branch: (self.tree, self.tree), _cleanup_worktree=lambda *a: None)
        sc.run(worker, env=env, now=NOW)

    def test_a_removed_copy_becomes_one_pull_request(self):
        gh = FakeGitHub(self.sha)
        self.run_week(gh, self.share)
        pull, = gh.sent("POST", "/pulls")
        self.assertEqual(pull["head"], "chore/weekly-cleanup-structure-2027-01-06")
        self.assertIn("`a.py` from line 1 and `b.py` from line 1", self.prompts[0])
        written = [path for _method, path, _body in gh.writes]
        self.assertLess(written.index(f"/repos/{REPO}/issues/40/comments"), written.index(f"/repos/{REPO}/pulls"))
        self.assertIn(self.key, gh.sent("POST", "/issues/40/comments")[0]["body"])

    def test_a_change_that_keeps_the_copy_is_refused(self):
        gh = FakeGitHub(self.sha)
        self.run_week(gh, lambda tree: (tree / "a.py").write_text("# touched\n" + BLOCK))
        self.assertEqual(gh.sent("POST", "/pulls"), [])
        self.assertIn("does not reduce the copied code", gh.sent("PATCH", "/issues/comments/77")[0]["body"])

    def test_a_smaller_new_copy_elsewhere_is_refused(self):
        other = "".join(f"result_{n} = another_value(origin_{n}, weight_{n})\n" for n in range(10))

        def edit(tree):
            self.share(tree)
            for name in ("c.py", "d.py"):
                (tree / name).write_text(other)

        gh = FakeGitHub(self.sha)
        self.run_week(gh, edit)
        self.assertEqual(gh.sent("POST", "/pulls"), [])
        self.assertIn("adds another copy", gh.sent("PATCH", "/issues/comments/77")[0]["body"])

    def test_once_a_week_and_never_the_same_block_twice(self):
        for notes in ([note("0" * 16, "2027-01-02T00:00:00Z")], [note(self.key, "2026-12-01T00:00:00Z")]):
            self.run_week(FakeGitHub(self.sha, notes=notes), self.share)
        self.assertEqual(self.prompts, [])

    def test_a_note_of_somebody_else_does_not_count(self):
        stranger = note(self.key, "2027-01-05T00:00:00Z", {"login": "someone", "type": "User"})
        self.run_week(FakeGitHub(self.sha, notes=[stranger]), self.share)
        self.assertEqual(len(self.prompts), 1)

    def test_only_repositories_that_ask_and_only_on_the_timer(self):
        self.run_week(FakeGitHub(self.sha, wanted=False), self.share)
        self.run_week(FakeGitHub(self.sha), self.share, env={**ENV, "GITHUB_EVENT_NAME": "workflow_dispatch"})
        self.run_week(FakeGitHub(self.sha), self.share, env={"GITHUB_EVENT_NAME": "schedule"})
        self.assertEqual(self.prompts, [])

    def test_no_quota_releases_the_attempt_and_no_write_access_stops_before_the_agent(self):
        gh = FakeGitHub(self.sha)
        self.run_week(gh, returncode=1, stderr="429 quota exceeded")
        self.assertEqual(len(gh.sent("DELETE", "/issues/comments/77")), 1)
        self.prompts.clear()
        self.run_week(FakeGitHub(self.sha, status=403), self.share)
        self.assertEqual(self.prompts, [])

    def test_a_private_repository_is_not_named_in_the_log(self):
        self.run_week(FakeGitHub(self.sha, private=True), self.share)
        self.assertEqual(self.lines, ["structure clean-up: a private repository: handled"])

    def test_blocks_an_agent_may_not_handle(self):
        lines = RATCHET.meaningful_lines(BLOCK)
        self.assertEqual(sc.find_copies({"gates/a.py": lines, "b.py": lines}), [])
        long = RATCHET.meaningful_lines("".join(f"value_{n} = compute_value(source_{n})\n" for n in range(70)))
        self.assertEqual(sc.find_copies({"a.py": long, "b.py": long}), [])

    def test_it_does_not_use_up_the_weekly_review_repair(self):
        pull = {"created_at": "2027-01-05T00:00:00Z", "user": BOT, "head": {"ref": "chore/weekly-cleanup-structure-2027-01-05"}}
        gh = types.SimpleNamespace(get=lambda path: [pull])
        self.assertFalse(wf.repaired_recently(gh, REPO, "agentops-autofix", NOW))
        self.assertTrue(wf.is_weekly_pr(pull, "agentops-autofix"))


if __name__ == "__main__":
    unittest.main()
