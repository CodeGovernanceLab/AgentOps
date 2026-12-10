"""Offline tests for bin/agentops-fix-worker. No network, no credentials."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_loader = importlib.machinery.SourceFileLoader("fix_worker", str(ROOT / "bin/agentops-fix-worker"))
_spec = importlib.util.spec_from_loader("fix_worker", _loader)
fw = importlib.util.module_from_spec(_spec)
_loader.exec_module(fw)

REPO = "acme/app"
SHA1 = "a" * 40
SHA2 = "b" * 40


class FakeGitHub:
    def __init__(self, routes: dict, *, claim_status: int = 201):
        self.routes = routes
        self.claim_status = claim_status
        self.writes: list[tuple[str, str, object]] = []

    def get(self, path: str):
        val = self.routes.get(path)
        return val() if callable(val) else val

    def pages(self, path: str, key=None):
        val = self.get(path) or []
        return val.get(key, []) if key and isinstance(val, dict) else val

    def call(self, method: str, path: str, body=None, accept=None):
        self.writes.append((method, path, body))
        if method == "POST" and path.endswith("/comments"):
            return self.claim_status, {"id": 999}
        return 200, {}


def make_pr(**over):
    base = {
        "number": 7,
        "state": "open",
        "draft": False,
        "title": "Fix parser",
        "body": "Summary\n\nAgent: codex@workstation\n",
        "html_url": f"https://github.com/{REPO}/pull/7",
        "labels": [{"name": "agent:needs-fix"}],
        "head": {"sha": SHA1, "ref": "fix/parser", "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
    }
    base.update(over)
    return base


class FixWorkerTests(unittest.TestCase):
    def test_is_eligible_pr_filters_forks_drafts_and_held_prs(self):
        self.assertEqual(fw.is_eligible_pr(REPO, make_pr()), (True, "ok"))
        self.assertEqual(fw.is_eligible_pr(REPO, make_pr(draft=True)), (False, "draft"))
        self.assertEqual(fw.is_eligible_pr(REPO, make_pr(state="closed")), (False, "not open"))
        self.assertEqual(
            fw.is_eligible_pr(REPO, make_pr(labels=[{"name": "agent:needs-fix"}, {"name": "do-not-merge/hold"}])),
            (False, "held"),
        )
        self.assertEqual(
            fw.is_eligible_pr(REPO, make_pr(labels=[{"name": "agent:needs-fix"}, {"name": "needs-human"}])),
            (False, "needs-human"),
        )
        self.assertEqual(
            fw.is_eligible_pr(REPO, make_pr(head={"sha": SHA1, "ref": "fix/x", "repo": {"full_name": "other/app"}})),
            (False, "cross-repository fork"),
        )
        self.assertEqual(
            fw.is_eligible_pr(REPO, make_pr(head={"sha": SHA1, "ref": "-bad", "repo": {"full_name": REPO}})),
            (False, "unsafe head ref"),
        )
        self.assertEqual(
            fw.is_eligible_pr(REPO, make_pr(head={"sha": SHA1, "ref": "feat/a..b", "repo": {"full_name": REPO}})),
            (False, "unsafe head ref"),
        )

    def test_extract_review_context_and_prompt_building(self):
        comments = [
            {
                "user": {"login": "cgl-ai-reviewer[bot]", "type": "Bot"},
                "body": "<!-- ai-review-receipt:v1 {\"review\":{}} -->\n- [MEDIUM] bug in parser",
            },
            {
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": '<!-- agentops-state {"last_head":"aaa"} -->\n**Autoland:** needs fix',
            },
        ]
        al_c, rev_c = fw.extract_review_context(comments, "cgl-agent-coordinator", {"cgl-ai-reviewer[bot]"})
        self.assertIn("needs fix", al_c)
        self.assertIn("bug in parser", rev_c)
        prompt = fw.build_fix_prompt(REPO, make_pr(), al_c, rev_c)
        self.assertIn("acme/app#7", prompt)
        self.assertIn("fix/parser", prompt)
        self.assertIn("bug in parser", prompt)
        self.assertIn("Never push to the default branch", prompt)

    def test_dry_run_reports_eligible_pr_without_claiming_or_running(self):
        with tempfile.TemporaryDirectory() as td:
            gh = FakeGitHub({
                f"/repos/{REPO}/pulls/7": make_pr(),
                f"/repos/{REPO}/issues/7/comments": [],
            })
            ran = []
            w = fw.FixWorker(
                {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_OWNERS": "acme"},
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh,
                dry=True,
                out=lambda *_: None,
                run_cmd=lambda *a, **kw: (ran.append(a), subprocess.CompletedProcess(a[0], 0))[1],
                state_file=Path(td) / "state.json",
            )
            msg = w.process_pr(REPO, 7)
            self.assertIn("would claim and run fix", msg)
            self.assertEqual(gh.writes, [])
            self.assertEqual(ran, [])

    def test_process_pr_claims_runs_configured_runner_and_dedupes_head_sha(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            mirror = td_path / "agent-work" / "acme__app"
            (mirror / ".git").mkdir(parents=True)
            pull_calls = {"n": 0}

            def get_pr():
                pull_calls["n"] += 1
                sha = SHA1 if pull_calls["n"] == 1 else SHA2
                return make_pr(head={"sha": sha, "ref": "fix/parser", "repo": {"full_name": REPO}})

            gh = FakeGitHub({
                f"/repos/{REPO}/pulls/7": get_pr,
                f"/repos/{REPO}/issues/7/comments": [
                    {
                        "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                        "body": '<!-- agentops-state {"last_head":"aaa"} -->\n**Autoland:** check test failed',
                    }
                ],
            })
            invoked = []

            def fake_run(cmd, **kw):
                invoked.append((cmd, kw))
                if cmd[:2] == ["my-runner", "--flag"]:
                    self.assertIn("check test failed", kw["input"])
                    self.assertEqual(kw["env"]["AGENTOPS_FIX_REPO"], REPO)
                    self.assertEqual(kw["env"]["AGENTOPS_FIX_PR"], "7")
                    self.assertEqual(kw["env"]["AGENTOPS_FIX_BRANCH"], "fix/parser")
                    self.assertTrue(Path(kw["env"]["AGENTOPS_FIX_PROMPT_FILE"]).is_file())
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            state_file = td_path / "state.json"
            w = fw.FixWorker(
                {
                    "AGENTOPS_AGENT": "codex@workstation",
                    "AGENTOPS_OWNERS": "acme",
                    "AGENTOPS_AGENT_DIR": str(td_path / "agent-work"),
                    "AGENTOPS_FIX_RUNNER": "my-runner --flag -",
                    "AGENTOPS_FIX_TIMEOUT": "120",
                },
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh,
                out=lambda *_: None,
                run_cmd=fake_run,
                state_file=state_file,
            )
            msg = w.process_pr(REPO, 7)
            self.assertEqual(msg, f"{REPO}#7: pushed fix {SHA2[:7]}")
            self.assertTrue(any(m == "POST" and p.endswith("/comments") and "agentops-claim" in b["body"] for m, p, b in gh.writes))
            self.assertTrue(any(c[0][:2] == ["my-runner", "--flag"] for c in invoked))
            self.assertTrue(any("worktree" in c[0] and "remove" in c[0] for c in invoked))

            # Same head SHA is skipped on the next tick.
            gh2 = FakeGitHub({
                f"/repos/{REPO}/pulls/7": make_pr(),
                f"/repos/{REPO}/issues/7/comments": [],
            })
            w2 = fw.FixWorker(
                {
                    "AGENTOPS_AGENT": "codex@workstation",
                    "AGENTOPS_OWNERS": "acme",
                    "AGENTOPS_FIX_RUNNER": "my-runner --flag -",
                },
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh2,
                out=lambda *_: None,
                run_cmd=fake_run,
                state_file=state_file,
            )
            msg2 = w2.process_pr(REPO, 7)
            self.assertIn("already attempted", msg2)
            self.assertEqual(gh2.writes, [])

    def test_claim_failure_skips_runner_and_does_not_record_attempt(self):
        with tempfile.TemporaryDirectory() as td:
            gh = FakeGitHub(
                {
                    f"/repos/{REPO}/pulls/7": make_pr(),
                    f"/repos/{REPO}/issues/7/comments": [],
                },
                claim_status=403,
            )
            ran = []
            state_file = Path(td) / "state.json"
            w = fw.FixWorker(
                {
                    "AGENTOPS_AGENT": "codex@workstation",
                    "AGENTOPS_OWNERS": "acme",
                    "AGENTOPS_FIX_RUNNER": "my-runner -",
                },
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh,
                out=lambda *_: None,
                run_cmd=lambda *a, **kw: ran.append(a),
                state_file=state_file,
            )
            msg = w.process_pr(REPO, 7)
            self.assertEqual(msg, f"{REPO}#7: claim failed")
            self.assertEqual(ran, [])
            self.assertEqual(fw.load_local_state(state_file), {})


if __name__ == "__main__":
    unittest.main()
