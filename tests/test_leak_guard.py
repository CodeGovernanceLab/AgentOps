#!/usr/bin/env python3
"""Offline unit tests for guards/leak_guard.py."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guards"))

import leak_guard  # noqa: E402


def make_app(parent: Path) -> tuple[Path, Path]:
    """Create the repository `app` with one committed file and return both paths."""
    repo = parent / "app"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    tracked = repo / "tracked.md"
    tracked.write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo, tracked


class LeakGuardTests(unittest.TestCase):
    def test_non_mutation_commands_always_allow(self) -> None:
        payload = {"toolCall": {"args": {"CommandLine": "git status && pytest -q"}}}
        allowed, reason = leak_guard.evaluate(payload, "antigravity")
        self.assertTrue(allowed)
        self.assertEqual(reason, "")

    def test_detects_four_leak_classes_using_runtime_samples(self) -> None:
        project_num = "1234" + "56789012"
        public_ip = ".".join(("93", "184", "216", "35"))
        samples = {
            "personal-tax-or-capital": "gh pr create --body 'owner " + "tax " + "resident details'",
            "gcp-wif-project-number": (
                f"git commit -m 'projects/{project_num}/locations/global/workloadIdentityPools/p'"
            ),
            "gcs-real-bucket": "gh issue create --body 'gs://" + "prod-runtime-bucket/data'",
            "public-ipv4": f"gh pr comment 1 --body 'host {public_ip}'",
        }
        for rule_id, cmd in samples.items():
            with self.subTest(rule=rule_id):
                allowed, reason = leak_guard.evaluate(
                    {"tool_input": {"command": cmd}}, "claude"
                )
                self.assertFalse(allowed)
                self.assertIn(rule_id, reason)
                self.assertNotIn(project_num, reason)
                self.assertNotIn(public_ip, reason)
                self.assertNotIn("prod-runtime-bucket", reason)

    def test_allows_placeholders_private_ips_doc_ips_and_versions(self) -> None:
        safe_cmd = (
            "git commit -m 'docs: use gs://<bucket>/path gs://example-demo "
            "10.0.0.1 192.168.1.5 127.0.0.1 192.0.2.10 203.0.113.7 v1.2.3.4'"
        )
        allowed, reason = leak_guard.evaluate({"tool_input": {"command": safe_cmd}}, "codex")
        self.assertTrue(allowed, reason)

    def test_detects_multiline_and_assignment_ipv4_and_git_minus_c_and_quoted_diff(self) -> None:
        public_ip = ".".join(("93", "184", "216", "35"))
        multiline = "git status\n  gh pr create --body 'gs://" + "live-bkt/data'"
        allowed, reason = leak_guard.evaluate({"tool_input": {"command": multiline}}, "claude")
        self.assertFalse(allowed)
        self.assertIn("gcs-real-bucket", reason)

        assign_hits = leak_guard.scan_text(f"HOST={public_ip}\nPORT=8080")
        self.assertIn("public-ipv4", assign_hits)
        colon_hits = leak_guard.scan_text(f"endpoint:{public_ip}")
        self.assertIn("public-ipv4", colon_hits)

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            repo = parent / "subrepo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / ".gitleaks.toml").write_text("title = 'rules'\n", encoding="utf-8")
            (repo / "配置.md").write_text("bucket=" + "gs://" + "real-bkt-quoted\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitleaks.toml", "配置.md"], cwd=repo, check=True)

            payload = {
                "cwd": str(parent),
                "tool_input": {"command": "git -C subrepo commit -m 'docs: update'"},
            }
            allowed, reason = leak_guard.evaluate(payload, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("staged diff", reason)

    def test_detects_cd_git_add_commit_am_and_body_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            repo, tracked = make_app(parent)

            # Combined git add + commit after cd from parent catches untracked/unstaged files.
            (repo / "notes.md").write_text("bucket=" + "gs://" + "staged-after-cd\n", encoding="utf-8")
            cd_add_commit = {
                "cwd": str(parent),
                "tool_input": {"command": "cd app && git add notes.md && git commit -m 'docs: notes'"},
            }
            allowed, reason = leak_guard.evaluate(cd_add_commit, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)

            # git commit -am catches tracked modifications without prior git add.
            (repo / "notes.md").unlink()
            tracked.write_text("bucket=" + "gs://" + "commit-am-bucket\n", encoding="utf-8")
            commit_am = {
                "cwd": str(parent),
                "tool_input": {"command": "cd app && git commit -am 'docs: update tracked'"},
            }
            allowed, reason = leak_guard.evaluate(commit_am, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)

            # gh pr create --body-file resolves relative to cd dir and blocks leaks.
            body_file = repo / "pr_body.md"
            body_file.write_text("my bucket is gs://" + "body-file-bucket\n", encoding="utf-8")
            gh_body_file = {
                "cwd": str(parent),
                "tool_input": {"command": "cd app && gh pr create --title test --body-file pr_body.md"},
            }
            allowed, reason = leak_guard.evaluate(gh_body_file, "claude")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("body file", reason)

            # git -C <repo> commit -F <file> resolves relative to repo_dir, and git push scans outgoing commits.
            msg_file = repo / "commit_msg.txt"
            msg_file.write_text("fix: point to gs://" + "commit-msg-file-bucket\n", encoding="utf-8")
            git_c_msg_file = {
                "cwd": str(parent),
                "tool_input": {"command": "git -C app commit --allow-empty -F commit_msg.txt"},
            }
            allowed, reason = leak_guard.evaluate(git_c_msg_file, "gemini")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("message file", reason)

            out = io.StringIO()
            with patch.object(sys, "stdin", io.StringIO(json.dumps(git_c_msg_file))), redirect_stdout(out):
                rc = leak_guard.main(["--host", "gemini"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["decision"], "deny")

    def test_detects_committed_leaks_on_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = make_app(Path(tmp))

            # Committed leak with clean index is still caught on git push.
            (repo / "committed_leak.md").write_text("uri=gs://" + "committed-push-bucket\n", encoding="utf-8")
            subprocess.run(["git", "add", "committed_leak.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: add config"], cwd=repo, check=True)
            push_cmd = {
                "cwd": str(repo),
                "tool_input": {"command": "git push origin HEAD"},
            }
            allowed, reason = leak_guard.evaluate(push_cmd, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("outgoing commits", reason)

            # Pushing another branch from a clean checked-out branch still catches >50 commit deep leaks.
            subprocess.run(["git", "checkout", "-q", "-b", "topic"], cwd=repo, check=True)
            for idx in range(52):
                subprocess.run(
                    ["git", "commit", "-q", "--allow-empty", "-m", f"chore: empty {idx}"],
                    cwd=repo,
                    check=True,
                )
            subprocess.run(["git", "checkout", "-q", "-b", "clean-head", "HEAD~53"], cwd=repo, check=True)
            push_topic = {
                "cwd": str(repo),
                "tool_input": {"command": "git push origin topic"},
            }
            allowed, reason = leak_guard.evaluate(push_topic, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("outgoing commits", reason)

    def test_scans_oversized_file_payloads_and_reused_commit_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(
                ["git", "commit", "-q", "--allow-empty", "-m", "docs: uri gs://" + "reused-msg-bucket"],
                cwd=repo,
                check=True,
            )

            # Reusing message via -C HEAD or --amend --no-edit is blocked even with clean index.
            for cmd in ("git commit --allow-empty -C HEAD", "git commit --amend --no-edit"):
                allowed, reason = leak_guard.evaluate(
                    {"cwd": str(repo), "tool_input": {"command": cmd}}, "codex"
                )
                self.assertFalse(allowed, cmd)
                self.assertIn("gcs-real-bucket", reason)
                self.assertIn("reused commit message", reason)

            # Oversized (> 512 KiB) message or body files are still stream-scanned completely.
            big_msg = repo / "big.txt"
            big_msg.write_text("gs://" + "oversized-bucket-line1\n" + ("clean line\n" * 60000), encoding="utf-8")
            self.assertGreater(big_msg.stat().st_size, 512 * 1024)
            for cmd, expected_src in (
                ("git commit --allow-empty -F big.txt", "message file"),
                ("gh pr create --title ok --body-file big.txt", "body file"),
            ):
                allowed, reason = leak_guard.evaluate(
                    {"cwd": str(repo), "tool_input": {"command": cmd}}, "claude"
                )
                self.assertFalse(allowed, cmd)
                self.assertIn("gcs-real-bucket", reason)
                self.assertIn(expected_src, reason)

            # Merge-conflict resolution introducing a leak is caught on git push even when parents are clean.
            merge_repo = Path(tmp) / "merge_repo"
            merge_repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=merge_repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=merge_repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=merge_repo, check=True)
            conflict_file = merge_repo / "merge_target.md"
            conflict_file.write_text("line=base\n", encoding="utf-8")
            subprocess.run(["git", "add", "merge_target.md"], cwd=merge_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add merge target"], cwd=merge_repo, check=True)
            base_branch = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=merge_repo, capture_output=True, text=True, check=True
            ).stdout.strip()
            subprocess.run(["git", "checkout", "-q", "-b", "merge-branch"], cwd=merge_repo, check=True)
            conflict_file.write_text("line=side-b\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-q", "-am", "side b clean"], cwd=merge_repo, check=True)
            subprocess.run(["git", "checkout", "-q", base_branch], cwd=merge_repo, check=True)
            conflict_file.write_text("line=side-a\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-q", "-am", "side a clean"], cwd=merge_repo, check=True)
            subprocess.run(["git", "merge", "--no-commit", "merge-branch"], cwd=merge_repo, check=False)
            conflict_file.write_text("uri=gs://" + "merge-conflict-bucket\n", encoding="utf-8")
            subprocess.run(["git", "add", "merge_target.md"], cwd=merge_repo, check=True)
            subprocess.run(["git", "commit", "-q", "--no-edit"], cwd=merge_repo, check=True)

            allowed, reason = leak_guard.evaluate(
                {"cwd": str(merge_repo), "tool_input": {"command": f"git push origin {base_branch}"}}, "codex"
            )
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("outgoing commits", reason)

    def test_scans_staged_diff_on_git_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            bad_file = repo / "notes.md"
            bad_file.write_text("bucket=" + "gs://" + "real-private-bucket\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.md"], cwd=repo, check=True)

            payload = {"cwd": str(repo), "tool_input": {"command": "git commit -m 'docs: update notes'"}}
            allowed, reason = leak_guard.evaluate(payload, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)
            self.assertIn("staged diff", reason)

    def test_cli_contracts_for_antigravity_and_claude_codex(self) -> None:
        bad_payload = json.dumps({"toolCall": {"args": {"CommandLine": "gh pr create --body 'gs://" + "live-bkt'"}}})
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(bad_payload)), redirect_stdout(out):
            rc = leak_guard.main(["--host", "antigravity"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["decision"], "deny")
        self.assertIn("gcs-real-bucket", parsed["reason"])

        bad_cli = json.dumps({"tool_input": {"command": "gh pr create --body 'gs://" + "live-bkt'"}})
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(bad_cli)), redirect_stderr(err):
            rc = leak_guard.main(["--host", "claude"])
        self.assertEqual(rc, 2)
        self.assertIn("gcs-real-bucket", err.getvalue())

    def test_cursor_top_level_command_denies_without_echoing_the_value(self) -> None:
        payload = {
            "command": "git commit -m 'gs://" + "live-bkt'",
            "cwd": ".",
            "sandbox": False,
        }
        allowed, reason = leak_guard.evaluate(payload, "cursor")
        self.assertFalse(allowed)
        self.assertIn("gcs-real-bucket", reason)
        self.assertNotIn("live-bkt", reason)

        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            rc = leak_guard.main(["--host", "cursor"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["permission"], "deny")
        self.assertIn("gcs-real-bucket", parsed["agent_message"])
        self.assertNotIn("live-bkt", parsed["agent_message"])

        safe = {"command": "git status", "cwd": "."}
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(safe))), redirect_stdout(out):
            rc = leak_guard.main(["--host", "cursor"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["permission"], "allow")

    def test_git_add_tracked_file_scans_added_lines_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            doc = repo / "doc.md"
            doc.write_text("historical bucket=gs://" + "legacy-private-bkt\n", encoding="utf-8")
            subprocess.run(["git", "add", "doc.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Adding a clean line to a tracked file must not trip on untouched historical lines.
            doc.write_text(
                "historical bucket=gs://" + "legacy-private-bkt\nclean new line\n",
                encoding="utf-8",
            )
            payload = {
                "cwd": str(repo),
                "tool_input": {"command": "git add doc.md && git commit -m 'docs: clean addition'"},
            }
            allowed, reason = leak_guard.evaluate(payload, "codex")
            self.assertTrue(allowed, msg=reason)

            # Adding a new secret line to the same tracked file is still blocked.
            doc.write_text(
                "historical bucket=gs://" + "legacy-private-bkt\nnew gs://" + "newly-leaked-bkt\n",
                encoding="utf-8",
            )
            allowed, reason = leak_guard.evaluate(payload, "codex")
            self.assertFalse(allowed)
            self.assertIn("gcs-real-bucket", reason)


if __name__ == "__main__":
    unittest.main()
