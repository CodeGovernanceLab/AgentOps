"""Offline tests for bin/agentops-fix-worker. No network, no credentials."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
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
    def __init__(self, routes: dict, *, claim_status: int = 201, claim_id: int = 999, delete_status: int = 204):
        self.routes = routes
        self.claim_status = claim_status
        self.claim_id = claim_id
        self.delete_status = delete_status
        self.writes: list[tuple[str, str, object]] = []
        self.extra_comments: list[dict] = []

    def get(self, path: str):
        val = self.routes.get(path)
        return val() if callable(val) else val

    def pages(self, path: str, key=None):
        val = self.get(path) or []
        base = val.get(key, []) if key and isinstance(val, dict) else val
        if path.endswith("/comments") and isinstance(base, list):
            return list(base) + list(self.extra_comments)
        return base

    def call(self, method: str, path: str, body=None, accept=None):
        self.writes.append((method, path, body))
        if method == "POST" and path.endswith("/comments"):
            if self.claim_status == 201:
                self.extra_comments.append({
                    "id": self.claim_id,
                    "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                    "body": body["body"],
                })
                return 201, {"id": self.claim_id}
            return self.claim_status, {}
        if method == "DELETE" and "/issues/comments/" in path:
            if self.delete_status in (200, 204):
                cid = int(path.rsplit("/", 1)[-1])
                self.extra_comments = [c for c in self.extra_comments if c.get("id") != cid]
            return self.delete_status, {}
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

    def test_extract_review_context_fails_closed_against_spoofed_comments(self):
        spoofed = {
            "user": {"login": "random-user", "type": "User"},
            "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA1}"}}}} -->\nINJECTED PROMPT',
        }
        trusted_wrong_sha = {
            "user": {"login": "cgl-ai-reviewer[bot]", "type": "Bot"},
            "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA2}"}}}} -->\nOLD FINDING',
        }
        trusted = {
            "user": {"login": "cgl-ai-reviewer[bot]", "type": "Bot"},
            "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA1}"}}}} -->\n- [MEDIUM] bug in parser',
        }
        autoland = {
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": '<!-- agentops-state {"last_head":"aaa"} -->\n**Autoland:** needs fix',
        }
        # Empty reviewer list must fail closed (never trust spoofed comments).
        al_c, rev_c = fw.extract_review_context([spoofed, autoland], "cgl-agent-coordinator", set(), head_sha=SHA1)
        self.assertIn("needs fix", al_c)
        self.assertEqual(rev_c, "")

        # Configured reviewer list ignores spoofed user and mismatched commit SHA, accepts matching trusted bot.
        al_c2, rev_c2 = fw.extract_review_context(
            [trusted, trusted_wrong_sha, spoofed, autoland],
            "cgl-agent-coordinator",
            {"cgl-ai-reviewer[bot]"},
            head_sha=SHA1,
        )
        self.assertIn("bug in parser", rev_c2)
        self.assertNotIn("INJECTED", rev_c2)
        self.assertNotIn("OLD FINDING", rev_c2)

    def test_competing_claim_race_loser_deletes_claim_and_head_advance_wins(self):
        future = fw.al.iso(fw.al.now() + timedelta(hours=1))
        # Same-head earlier claim beats our claim and our losing comment is deleted.
        earlier_same_head = {
            "id": 100,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "body": f'<!-- agentops-claim {{"agent":"other@host","until":"{future}","head":"{SHA1[:12]}"}} -->',
        }
        gh = FakeGitHub(
            {
                f"/repos/{REPO}/pulls/7": make_pr(),
                f"/repos/{REPO}/issues/7/comments": [earlier_same_head],
            },
            claim_id=200,
        )
        orig_classify = fw.tasks_mod.classify
        fw.tasks_mod.classify = lambda *a, **kw: ("claimable", None)
        try:
            ran = []
            w = fw.FixWorker(
                {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_RUNNER": "my-runner -"},
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh,
                out=lambda *_: None,
                run_cmd=lambda *a, **kw: ran.append(a),
            )
            # Test claim_pr directly for same-head race loss -> deletes losing comment (id=200).
            st_race, reason = w.claim_pr(gh, REPO, 7, SHA1, 2.0)
            self.assertEqual(st_race, "lost")
            self.assertIn("lost claim race", reason)
            self.assertTrue(any(m == "DELETE" and p.endswith("/issues/comments/200") for m, p, _ in gh.writes))
            # Deleted losing claim must not count toward head_claim_attempts.
            count, _ = fw.head_claim_attempts(gh.pages(f"/repos/{REPO}/issues/7/comments"), "cgl-agent-builder", SHA1)
            self.assertEqual(count, 1)

            # Active claim on an OLD head (SHA1) must NOT make a NEW head (SHA2) lose the claim race.
            gh_new = FakeGitHub(
                {
                    f"/repos/{REPO}/pulls/7": make_pr(head={"sha": SHA2, "ref": "fix/parser", "repo": {"full_name": REPO}}),
                    f"/repos/{REPO}/issues/7/comments": [earlier_same_head],
                },
                claim_id=201,
            )
            st_new, _ = w.claim_pr(gh_new, REPO, 7, SHA2, 2.0)
            self.assertEqual(st_new, "claimed")

            # Claim HTTP 403 returns error outcome (not skipped).
            gh_403 = FakeGitHub({f"/repos/{REPO}/pulls/7": make_pr(), f"/repos/{REPO}/issues/7/comments": []}, claim_status=403)
            w_403 = fw.FixWorker(
                {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_RUNNER": "my-runner -"},
                token_fn=lambda r, o: "tok",
                client=lambda tok: gh_403,
                out=lambda *_: None,
                err_out=lambda *_: None,
            )
            outcome_403, msg_403 = w_403.process_pr(REPO, 7)
            self.assertEqual(outcome_403, "error")
            self.assertIn("HTTP 403", msg_403)

            # DELETE failure on race-losing claim surfaces as error instead of silently succeeding.
            gh_del_fail = FakeGitHub(
                {f"/repos/{REPO}/pulls/7": make_pr(), f"/repos/{REPO}/issues/7/comments": [earlier_same_head]},
                claim_id=202,
                delete_status=500,
            )
            st_del, msg_del = w.claim_pr(gh_del_fail, REPO, 7, SHA1, 2.0)
            self.assertEqual(st_del, "error")
            self.assertIn("delete failed (HTTP 500)", msg_del)
        finally:
            fw.tasks_mod.classify = orig_classify

    def test_main_exit_code_fails_on_any_error_and_succeeds_when_clean(self):
        from unittest import mock

        with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
            with mock.patch.object(fw.FixWorker, "run_once", return_value=[("skipped", "a"), ("error", "b")]):
                self.assertEqual(fw.main([]), 1)
            with mock.patch.object(fw.FixWorker, "run_once", return_value=[("skipped", "a"), ("acted", "b")]):
                self.assertEqual(fw.main([]), 0)
            with mock.patch.object(fw.FixWorker, "run_once", return_value=[]):
                self.assertEqual(fw.main([]), 0)

    def test_server_side_head_attempt_limit_prevents_ephemeral_runner_loops(self):
        expired = fw.al.iso(fw.al.now() - timedelta(hours=1))
        prior_claims = [
            {
                "id": 10 + i,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "body": f'<!-- agentops-claim {{"agent":"actions-autofix@github","until":"{expired}","head":"{SHA1[:12]}"}} -->',
            }
            for i in range(2)
        ]
        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": make_pr(body="Agent: actions-autofix@github\n"),
            f"/repos/{REPO}/issues/7/comments": prior_claims,
        })
        w = fw.FixWorker(
            {
                "AGENTOPS_AGENT": "actions-autofix@github",
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_FIX_RUNNER": "opencode run",
                "AGENTOPS_FIX_MAX_ATTEMPTS": "2",
            },
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
        )
        outcome, msg = w.process_pr(REPO, 7)
        self.assertEqual(outcome, "skipped")
        self.assertIn("max 2 attempts reached", msg)
        self.assertEqual(gh.writes, [])

    def test_prepare_worktree_with_real_local_git_repo_and_sha_check(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            origin = td_path / "origin.git"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            seed = td_path / "seed"
            subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(seed), "checkout", "-b", "fix/parser"], check=True, capture_output=True)
            (seed / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(seed), "commit", "-m", "v1"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "fix/parser"], check=True, capture_output=True)
            sha_v1 = subprocess.run(["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

            # Pre-populate mirror from local origin so _prepare_worktree exercises reused mirror + explicit refspec.
            agent_dir = td_path / "agent-work"
            mirror = agent_dir / fw.repo_slug(REPO)
            subprocess.run(["git", "clone", str(origin), str(mirror)], check=True, capture_output=True)

            # Push v2 to origin so reused mirror must fetch updated refspec.
            (seed / "a.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "commit", "-am", "v2"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "origin", "fix/parser"], check=True, capture_output=True)
            sha_v2 = subprocess.run(["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

            w = fw.FixWorker({"AGENTOPS_AGENT": "codex@host", "AGENTOPS_AGENT_DIR": str(agent_dir)})
            # Wrong SHA fails closed.
            with self.assertRaisesRegex(RuntimeError, "head sha mismatch"):
                w._prepare_worktree(REPO, "fix/parser", sha_v1)

            # Matching SHA checks out exact v2 in an isolated worktree and cleans up.
            m_path, wt = w._prepare_worktree(REPO, "fix/parser", sha_v2)
            try:
                self.assertEqual((wt / "a.txt").read_text(encoding="utf-8"), "v2\n")
            finally:
                w._cleanup_worktree(m_path, wt)
            self.assertFalse(wt.exists())

    def test_discover_candidates_run_once_max_prs_and_runner_failure(self):
        gh = FakeGitHub({
            f"/search/issues?q=is%3Apr%20is%3Aopen%20user%3Aacme%20author%3Aapp/cgl-agent-builder%20label%3A%22agent%3Aneeds-fix%22": {
                "items": [
                    {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 7},
                    {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 8},
                ]
            },
            f"/repos/{REPO}/pulls/7": make_pr(number=7),
            f"/repos/{REPO}/pulls/8": make_pr(number=8),
            f"/repos/{REPO}/issues/7/comments": [],
            f"/repos/{REPO}/issues/8/comments": [],
        })
        errors = []
        w = fw.FixWorker(
            {
                "AGENTOPS_AGENT": "codex@workstation",
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_FIX_RUNNER": "my-runner -",
            },
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
            err_out=errors.append,
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom") if cmd[0] == "my-runner" else subprocess.CompletedProcess(cmd, 0, stdout=SHA1 + "\n", stderr=""),
        )
        # Patch _prepare_worktree to avoid real git in this mock test.
        with tempfile.TemporaryDirectory() as td:
            w._prepare_worktree = lambda r, ref, sha: (Path(td), Path(td))
            w._cleanup_worktree = lambda m, wt: None
            res = w.run_once(max_prs=1)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], "error")
        self.assertIn("runner exited 1", res[0][1])
        self.assertTrue(any("boom" in e for e in errors))

    def test_batch_cleanup_pr_is_capped_at_one_attempt(self):
        expired = (fw.al.now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        one_attempt = {
            "id": 10,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "body": f'{fw.tasks_mod.CLAIM_MARK}{json.dumps({"agent": "a", "until": expired, "head": SHA1[:12]})} -->',
        }
        pr = make_pr(changed_files=2, additions=20, deletions=10)
        pr["head"]["ref"] = "chore/weekly-cleanup-2026-12-14"
        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": pr,
            f"/repos/{REPO}/issues/7/comments": [one_attempt],
        })
        w = fw.FixWorker(
            {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_FIX_MAX_ATTEMPTS": "3", "AGENTOPS_FIX_RUNNER": "true"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
        )
        outcome, msg = w.process_pr(REPO, 7)
        self.assertEqual(outcome, "skipped")
        self.assertIn("max 1 attempts reached", msg)

    def test_batch_cleanup_pr_skips_when_diff_budget_exceeded(self):
        pr = make_pr(
            labels=[{"name": "agent:needs-fix"}, {"name": "batch-hygiene"}],
            changed_files=6,
            additions=50,
            deletions=10,
        )
        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": pr,
            f"/repos/{REPO}/issues/7/comments": [],
        })
        w = fw.FixWorker(
            {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_FIX_RUNNER": "true"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
        )
        outcome, msg = w.process_pr(REPO, 7)
        self.assertEqual(outcome, "skipped")
        self.assertIn("batch cleanup budget exceeded", msg)

    def test_runner_timeout_returns_non_fatal_timeout_outcome(self):
        from unittest import mock

        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": make_pr(),
            f"/repos/{REPO}/issues/7/comments": [],
        })
        errors: list[str] = []

        def fake_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="opencode", timeout=480)

        w = fw.FixWorker(
            {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_FIX_RUNNER": "opencode run", "AGENTOPS_FIX_TIMEOUT": "480"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
            err_out=errors.append,
            run_cmd=fake_run,
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                res = w.run_once(repo=REPO, pr_num=7, max_prs=1)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], "timeout")
        self.assertIn("timed out", res[0][1])
        self.assertTrue(any("timed out" in e for e in errors))
        with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
            with mock.patch.object(fw.FixWorker, "run_once", return_value=res):
                self.assertEqual(fw.main([]), 0)

    def test_is_quota_exhausted_detects_limits_without_false_positives(self):
        self.assertTrue(fw.is_quota_exhausted("Error: HTTP 429 Too Many Requests"))
        self.assertTrue(fw.is_quota_exhausted("", "API error: insufficient_quota for account"))
        self.assertTrue(fw.is_quota_exhausted("Provider error: quota exceeded, please upgrade"))
        self.assertTrue(fw.is_quota_exhausted("Error: out of credits on opencode-go"))
        self.assertTrue(fw.is_quota_exhausted("Error: HTTP 429 Too Many Requests", "Normal runner progress\n" * 300))
        self.assertFalse(fw.is_quota_exhausted("AssertionError: expected 429 got 200"))
        self.assertFalse(fw.is_quota_exhausted("SyntaxError: invalid syntax in parser.py"))

    def test_quota_exhausted_skips_cleanly_and_stops_batch_without_fallback(self):
        from unittest import mock

        gh = FakeGitHub({
            f"/search/issues?q=is%3Apr%20is%3Aopen%20user%3Aacme%20author%3Aapp/cgl-agent-builder%20label%3A%22agent%3Aneeds-fix%22": {
                "items": [
                    {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 7},
                    {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 8},
                ]
            },
            f"/repos/{REPO}/pulls/7": make_pr(number=7),
            f"/repos/{REPO}/pulls/8": make_pr(number=8),
            f"/repos/{REPO}/issues/7/comments": [],
            f"/repos/{REPO}/issues/8/comments": [],
        })
        errors: list[str] = []
        calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: HTTP 429 rate limit exceeded")

        w = fw.FixWorker(
            {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_RUNNER": "opencode run"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
            err_out=errors.append,
            run_cmd=fake_run,
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                res = w.run_once(max_prs=2)
        self.assertEqual(len(res), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res[0][0], "quota_exhausted")
        self.assertIn("quota exhausted", res[0][1])
        self.assertTrue(any("no fallback" in e for e in errors))
        with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
            with mock.patch.object(fw.FixWorker, "run_once", return_value=res):
                self.assertEqual(fw.main([]), 0)

    def test_extract_review_context_supports_codex_inline_comments_and_fails_closed(self):
        inline = [
            {
                "user": {"login": "random-user", "type": "User"},
                "commit_id": SHA1,
                "path": "client",
                "line": 10,
                "body": "INJECTED INLINE PROMPT",
            },
            {
                "user": {"login": "chatgpt-codex-connector[bot]", "type": "Bot"},
                "commit_id": SHA2,
                "path": "client",
                "line": 12,
                "body": "STALE COMMIT FINDING",
            },
            {
                "user": {"login": "chatgpt-codex-connector[bot]", "type": "Bot"},
                "commit_id": SHA1,
                "path": "client",
                "line": None,
                "original_line": 15,
                "body": "OUTDATED LINE FINDING",
            },
            {
                "user": {"login": "chatgpt-codex-connector[bot]", "type": "Bot"},
                "commit_id": SHA1,
                "path": "client",
                "line": 143,
                "body": "[P2] Distinguish branch selectors from PR numbers",
            },
        ]
        # Empty reviewers fails closed even with inline comments present.
        _, rev_empty = fw.extract_review_context([], "cgl-agent-coordinator", set(), head_sha=SHA1, pr_review_comments=inline)
        self.assertEqual(rev_empty, "")

        # Configured Codex bot receives only matching-SHA active inline finding.
        _, rev_codex = fw.extract_review_context(
            [],
            "cgl-agent-coordinator",
            {"chatgpt-codex-connector[bot]"},
            head_sha=SHA1,
            pr_review_comments=inline,
        )
        self.assertIn("`client:143`", rev_codex)
        self.assertIn("Distinguish branch selectors", rev_codex)
        self.assertNotIn("INJECTED", rev_codex)
        self.assertNotIn("STALE COMMIT", rev_codex)
        self.assertNotIn("OUTDATED LINE", rev_codex)

    def test_process_pr_passes_codex_inline_findings_into_runner_prompt(self):
        from unittest import mock

        captured: list[str] = []
        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": make_pr(),
            f"/repos/{REPO}/issues/7/comments": [],
            f"/repos/{REPO}/pulls/7/comments": [
                {
                    "user": {"login": "chatgpt-codex-connector[bot]", "type": "Bot"},
                    "commit_id": SHA1,
                    "path": "bin/tool",
                    "line": 42,
                    "body": "[P1] Handle empty payload cleanly",
                }
            ],
            f"/repos/{REPO}/pulls/7/reviews": [],
        })

        def fake_run(cmd, **kw):
            captured.append(kw.get("input") or "")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        w = fw.FixWorker(
            {
                "AGENTOPS_AGENT": "codex@workstation",
                "AGENTOPS_FIX_RUNNER": "opencode run",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
            run_cmd=fake_run,
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                outcome, _ = w.process_pr(REPO, 7)
        self.assertEqual(outcome, "acted")
        self.assertEqual(len(captured), 1)
        self.assertIn("`bin/tool:42`", captured[0])
        self.assertIn("Handle empty payload cleanly", captured[0])

    def test_pre_push_marker_written_before_runner_and_aborts_on_post_failure(self):
        from unittest import mock
        from gates.notification_tier import detect_unattended_agent

        events: list[str] = []
        head_state = {"sha": SHA1}

        class OrderedGitHub(FakeGitHub):
            def __init__(self, routes: dict, *, fail_marker: bool = False):
                super().__init__(routes)
                self.fail_marker = fail_marker

            def call(self, method: str, path: str, body=None, accept=None):
                body_text = (body or {}).get("body", "") if isinstance(body, dict) else ""
                if method == "POST" and "<!-- agentops-autofix-pushed " in body_text:
                    events.append("pre_push_marker")
                    if self.fail_marker:
                        self.writes.append((method, path, body))
                        return 500, {"message": "server error"}
                if method == "PATCH" and "<!-- agentops-autofix-pushed " in body_text:
                    events.append("post_push_patch")
                return super().call(method, path, body=body, accept=accept)

        def pr_route():
            return make_pr(
                body="Summary\n\nAgent: actions-autofix@github\n",
                head={"sha": head_state["sha"], "ref": "fix/parser", "repo": {"full_name": REPO}},
            )

        # Case 1: marker POST succeeds before runner runs; runner pushes SHA2; marker patched with SHA2.
        gh_ok = OrderedGitHub({
            f"/repos/{REPO}/pulls/7": pr_route,
            f"/repos/{REPO}/issues/7/comments": [],
        })

        def fake_run_push(cmd, **kw):
            events.append("runner_invoked")
            head_state["sha"] = SHA2
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        w_ok = fw.FixWorker(
            {"AGENTOPS_AGENT": "actions-autofix@github", "AGENTOPS_FIX_RUNNER": "opencode run"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh_ok,
            out=lambda *_: None,
            err_out=lambda *_: None,
            run_cmd=fake_run_push,
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                outcome_ok, _ = w_ok.process_pr(REPO, 7)
        self.assertEqual(outcome_ok, "acted")
        self.assertEqual(events, ["pre_push_marker", "runner_invoked", "post_push_patch"])

        # Pre-push marker alone (before any post-push update) flags PR as unattended on pushed head.
        pre_comment = next(
            c for c in gh_ok.extra_comments if "<!-- agentops-autofix-pushed " in (c.get("body") or "")
        )
        is_unattended, sigs = detect_unattended_agent(
            make_pr(head={"sha": SHA2, "ref": "fix/parser", "repo": {"full_name": REPO}}),
            comments=[pre_comment],
            pr_commits=[{"sha": SHA1}, {"sha": SHA2}],
        )
        self.assertTrue(is_unattended)
        self.assertIn("autofix-pushed:actions-autofix@github", sigs)

        # Case 2: marker POST fails -> push/runner MUST be aborted.
        events.clear()
        head_state["sha"] = SHA1
        gh_fail = OrderedGitHub(
            {f"/repos/{REPO}/pulls/7": pr_route, f"/repos/{REPO}/issues/7/comments": []},
            fail_marker=True,
        )
        w_fail = fw.FixWorker(
            {"AGENTOPS_AGENT": "actions-autofix@github", "AGENTOPS_FIX_RUNNER": "opencode run"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh_fail,
            out=lambda *_: None,
            err_out=lambda *_: None,
            run_cmd=fake_run_push,
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                outcome_fail, msg_fail = w_fail.process_pr(REPO, 7)
        self.assertEqual(outcome_fail, "error")
        self.assertIn("pre-push marker failed", msg_fail)
        self.assertEqual(events, ["pre_push_marker"])

    def test_autofix_token_role_and_autofix_bot_claim_race(self):
        from unittest import mock

        roles_requested: list[tuple[str, str]] = []

        class AutofixClaimFakeGitHub(FakeGitHub):
            def call(self, method: str, path: str, body=None, accept=None):
                self.writes.append((method, path, body))
                if method == "POST" and path.endswith("/comments"):
                    self.extra_comments.append({
                        "id": self.claim_id,
                        "user": {"login": "agentops-autofix[bot]", "type": "Bot"},
                        "body": body["body"],
                    })
                    return 201, {"id": self.claim_id}
                return super().call(method, path, body, accept)

        gh = AutofixClaimFakeGitHub({
            f"/repos/{REPO}/pulls/7": make_pr(body="Summary\n\nAgent: actions-autofix@github\n"),
            f"/repos/{REPO}/issues/7/comments": [],
        })
        w = fw.FixWorker(
            {
                "AGENTOPS_AGENT": "actions-autofix@github",
                "AGENTOPS_AUTOFIX_APP_ID": "9999999",
                "AGENTOPS_AUTOFIX_LOGIN": "agentops-autofix[bot]",
                "AGENTOPS_FIX_TOKEN_ROLE": "autofix",
                "AGENTOPS_FIX_RUNNER": "opencode run",
            },
            token_fn=lambda role, owner: (roles_requested.append((role, owner)) or "tok"),
            client=lambda tok: gh,
            out=lambda *_: None,
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                outcome, _ = w.process_pr(REPO, 7)
        self.assertEqual(outcome, "acted")
        self.assertEqual(roles_requested, [("autofix", "acme")])
        # Active autofix-authored claim blocks duplicate attempt on the same head.
        attempts, active = fw.head_claim_attempts(gh.extra_comments, w.claim_bots, SHA1)
        self.assertEqual(attempts, 1)
        self.assertTrue(active)


if __name__ == "__main__":
    unittest.main()
