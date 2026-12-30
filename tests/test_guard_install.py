"""Offline tests for guards/install.py and for the guards as Git hooks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "guards/install.py"
ADDRESS = ".".join(("93", "184", "216", "35"))
ZERO = "0" * 40


class InstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.guards = self.home / ".config/agentops/guards"

    def run_install(self, *args: str) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        return subprocess.run(
            [sys.executable, str(INSTALL), *args], env=env, capture_output=True, text=True, check=False
        )

    def guard(self, name: str, *args: str, stdin: str = "", cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.guards / f"{name}.py"), *args],
            input=stdin, capture_output=True, text=True, check=False, cwd=cwd or self.home,
        )

    def test_preview_writes_nothing(self) -> None:
        (self.home / ".codex").mkdir()
        run = self.run_install()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("would install", run.stdout)
        self.assertFalse((self.home / ".config").exists())
        self.assertEqual(list((self.home / ".codex").iterdir()), [])

    def test_only_present_tools_and_one_copy_of_the_scripts(self) -> None:
        for name in (".claude", ".cursor", ".gemini/config"):
            (self.home / name).mkdir(parents=True)
        old = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "python3 /old/leak_guard.py --host claude"},
            {"type": "command", "command": "mine"},
        ]}]}}
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps(old))
        settings.chmod(0o600)
        self.assertEqual(self.run_install("--apply").returncode, 0)
        self.assertFalse((self.home / ".codex").exists())
        data = json.loads(settings.read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        shell, service = data["hooks"]["PreToolUse"]
        self.assertEqual([entry["command"].split("/")[-1] for entry in shell["hooks"]],
                         ["leak_guard.py --host claude", "mine", "cloud_naming_guard.py --host claude"])
        self.assertEqual(service["matcher"], "mcp_.*")
        for path in (".claude/settings.json", ".cursor/hooks.json", ".gemini/config/hooks.json"):
            self.assertIn(str(self.guards), (self.home / path).read_text())
        self.assertEqual(len(list((self.home / ".config/agentops/backups").rglob("*settings.json"))), 1)
        again = self.run_install("--apply").stdout.splitlines()
        self.assertTrue(all(line.endswith(("unchanged", "worded differently")) for line in again), again)

    def test_missing_shared_rules_are_reported_and_not_written(self) -> None:
        rules = self.home / ".codex/AGENTS.md"
        rules.parent.mkdir()
        shared = (ROOT / "guards/rules/agents-portable.md").read_text(encoding="utf-8")
        rules.write_text(shared + "- a rule of this machine\n", encoding="utf-8")
        self.assertNotIn("shared rules", self.run_install("--apply").stdout)
        rules.write_text("- a rule of this machine\n", encoding="utf-8")
        self.assertIn("5 shared rules missing", self.run_install("--apply").stdout)
        self.assertEqual(rules.read_text(encoding="utf-8"), "- a rule of this machine\n")

    def test_broken_settings_stop_before_anything_is_written(self) -> None:
        (self.home / ".codex").mkdir()
        (self.home / ".codex/hooks.json").write_text("{broken")
        self.assertEqual(self.run_install("--apply").returncode, 1)
        self.assertFalse(self.guards.exists())

    def test_installed_guards_answer_every_tool(self) -> None:
        self.assertEqual(self.run_install("--apply").returncode, 0)
        command = f"gh pr comment 1 --body 'host {ADDRESS}'"
        for host in ("claude", "codex", "cursor", "antigravity", "gemini"):
            payload = {"tool_name": "Bash", "tool_input": {"command": command}}
            if host == "antigravity":
                payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
            run = self.guard("leak_guard", "--host", host, stdin=json.dumps(payload))
            with self.subTest(host=host):
                self.assertTrue(run.returncode == 2 or '"deny"' in run.stdout, run)
                self.assertNotIn(ADDRESS, run.stdout + run.stderr)

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null"]
        return subprocess.run(["git", *identity, *args], cwd=self.home / "repo", capture_output=True,
                              text=True, check=True).stdout.strip()

    def test_git_hooks_block_leaks_from_any_program(self) -> None:
        self.assertEqual(self.run_install("--apply").returncode, 0)
        repo = self.home / "repo"
        repo.mkdir()
        self.git("init", "-q")
        (repo / "a.txt").write_text("clean\n")
        self.git("add", ".")
        self.git("commit", "-qm", "clean")
        clean = self.git("rev-parse", "HEAD")
        line = f"refs/heads/x {clean} refs/heads/x {ZERO}\n"
        self.assertEqual(self.guard("leak_guard", "--git", "pre-push", stdin=line, cwd=repo).returncode, 0)

        (repo / "a.txt").write_text(f"host {ADDRESS}\n")
        self.git("add", ".")
        self.assertEqual(self.guard("leak_guard", "--git", "pre-commit", cwd=repo).returncode, 1)
        self.git("commit", "-qm", "leak")
        leak = self.git("rev-parse", "HEAD")
        for old in (clean, ZERO, "1" * 40):
            run = self.guard("leak_guard", "--git", "pre-push", "origin", "url",
                             stdin=f"refs/heads/x {leak} refs/heads/x {old}\n", cwd=repo)
            self.assertEqual(run.returncode, 1, old)
            self.assertNotIn(ADDRESS, run.stderr)
        deletion = f"(delete) {ZERO} refs/heads/x {leak}\n"
        self.assertEqual(self.guard("leak_guard", "--git", "pre-push", stdin=deletion, cwd=repo).returncode, 0)

        message = repo / "message"
        message.write_text(f"fix: {ADDRESS}\n")
        self.assertEqual(self.guard("leak_guard", "--git", "commit-msg", str(message), cwd=repo).returncode, 1)
        message.write_text(f"fix: remove it\n# {'-' * 24} >8 {'-' * 24}\n-host {ADDRESS}\n")
        self.assertEqual(self.guard("leak_guard", "--git", "commit-msg", str(message), cwd=repo).returncode, 0)

    def test_git_hooks_block_when_the_scan_fails(self) -> None:
        self.assertEqual(self.run_install("--apply").returncode, 0)
        unknown = f"refs/heads/x {'1' * 40} refs/heads/x {ZERO}\n"
        self.assertEqual(self.guard("leak_guard", "--git", "pre-push", stdin=unknown).returncode, 1)
        self.assertEqual(self.guard("leak_guard", "--git", "pre-commit").returncode, 1)
        self.assertEqual(self.guard("leak_guard", "--git", "commit-msg", "missing").returncode, 1)


if __name__ == "__main__":
    unittest.main()
