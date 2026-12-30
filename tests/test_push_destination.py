#!/usr/bin/env python3
"""A push is checked against its destination, not against every known remote."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guards"))

from git_scan import scan_outgoing_commits, scan_pushed_refs  # noqa: E402

LEAK = "uri=gs://" + "private-history-bucket\n"


class PushDestinationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "work"
        for name in ("private", "public"):
            self.run_git(self.base, "init", "-q", "--bare", f"{name}.git")
        self.run_git(self.base, "init", "-q", "-b", "main", "work")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        for name in ("private", "public"):
            self.git("remote", "add", name, str(self.base / f"{name}.git"))
        self.commit("clean.md", "clean\n")
        self.git("push", "-q", "public", "main")
        self.commit("notes.md", LEAK)
        self.git("push", "-q", "-u", "private", "main")
        self.head = self.git("rev-parse", "HEAD")

    @staticmethod
    def run_git(directory: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(directory), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def git(self, *args: str) -> str:
        return self.run_git(self.repo, *args)

    def commit(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", f"docs: add {name}")

    def hook(self, remote: str, old: str = "0" * 40) -> set[str]:
        return scan_pushed_refs(self.repo, [f"refs/heads/t {self.head} refs/heads/t {old}"], remote)

    def test_history_of_another_remote_is_not_published_yet(self) -> None:
        self.assertIn("gcs-real-bucket", self.hook("public"))
        for args in (
            ["public", "main:topic"], ["public", "main"], ["public"], ["public", "--all"],
            [str(self.base / "public.git"), "main:topic"],
        ):
            with self.subTest(args=args):
                self.assertIn("gcs-real-bucket", scan_outgoing_commits(self.repo, args))

    def test_history_at_the_destination_is_not_scanned_again(self) -> None:
        self.assertEqual(self.hook("private"), set())
        self.assertEqual(self.hook(str(self.base / "private")), set())
        for args in ([], ["private"], ["private", "main:topic"], ["private", "--all"]):
            with self.subTest(args=args):
                self.assertEqual(scan_outgoing_commits(self.repo, args), set())

    def test_the_default_destination_can_differ_from_the_upstream(self) -> None:
        self.git("config", "remote.pushDefault", "public")
        self.assertIn("gcs-real-bucket", scan_outgoing_commits(self.repo, []))

    def test_unknown_destination_scans_everything_but_the_replaced_commit(self) -> None:
        elsewhere = str(self.base / "elsewhere.git")
        self.assertIn("gcs-real-bucket", self.hook(elsewhere))
        self.assertEqual(self.hook(elsewhere, old=self.head), set())


if __name__ == "__main__":
    unittest.main()
