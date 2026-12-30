#!/usr/bin/env python3
"""Tests for both guard hooks on browser tools, service tools and HTTP uploads."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guards"))
import cloud_naming_guard as guard  # noqa: E402
import leak_guard  # noqa: E402
import leak_rules  # noqa: E402


class GuardToolTests(unittest.TestCase):
    def test_direct_browser_tools_follow_the_console_rules(self) -> None:
        console = "https://console.cloud.google.com/"
        nav = "mcp__playwright__browser_navigate"
        cases = (
            (nav, {"url": console + "run?project=other-billing-app"}, False),
            (nav, {"url": console + "run?project=example-advisor-app"}, True),
            (nav, {"url": console + "projectcreate"}, False),
            (nav, {"url": "https://example.com/create"}, True),
            ("mcp__claude-in-chrome__navigate", {"url": console + "run?project=other-billing-app"}, False),
            ("mcp__playwright__browser_click", {"element": "Reveal the client secret"}, False),
            ("mcp__playwright__browser_type", {"element": "Search", "text": "show me the client secret"}, True),
            ("mcp__github__get_file", {"url": console + "projectcreate"}, True),
            ("Bash", {"command": f"playwright-cli open {console}projectcreate"}, False),
            ("Bash", {"command": "playwright-cli open https://example.com"}, True),
        )
        for name, args, expected in cases:
            with self.subTest(tool=name, args=args):
                payload = {"tool_name": name, "tool_input": args, "cwd": "/w/example-advisor-app"}
                result = guard.evaluate(payload, "claude")
                self.assertEqual(result[0], expected, result)

    def test_user_can_approve_a_project_for_direct_browser_tools(self) -> None:
        payload = {
            "tool_name": "mcp__playwright__browser_navigate",
            "tool_input": {"url": "https://console.cloud.google.com/run?project=other-billing-app"},
            "cwd": "/w/example-advisor-app",
        }
        with patch.dict("os.environ", {"CLOUD_GUARD_APPROVED_PROJECTS": "x-app, other-billing-app"}):
            self.assertTrue(guard.evaluate(payload, "claude")[0])

    def test_http_uploads_are_scanned_but_addresses_are_not(self) -> None:
        public_ip = ".".join(("93", "184", "216", "35"))
        bucket = "gs://" + "prod-runtime-bucket/data"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "note.txt").write_text(bucket, encoding="utf-8")
            blocked = (
                f"curl -d 'host {public_ip}' https://example.com",
                "curl --data=@note.txt https://example.com",
                "curl -F file=@note.txt https://example.com",
                "curl -T note.txt https://example.com",
                f"gh api repos/o/r/issues -f body='{bucket}'",
                "gh api repos/o/r/issues --input note.txt",
                "gh gist create note.txt",
                "gh release create v1 --notes-file note.txt",
                f"gh pr review 1 --comment -b '{bucket}'",
            )
            allowed = (f"curl http://{public_ip}/health", "gh api repos/o/r/pulls", f"echo {public_ip}")
            for cmd in (*blocked, *allowed):
                with self.subTest(cmd=cmd):
                    result = leak_guard.evaluate({"cwd": tmp, "tool_input": {"command": cmd}}, "claude")
                    self.assertEqual(result[0], cmd in allowed, result)

    def test_mcp_tools_that_write_are_scanned(self) -> None:
        bucket = {"body": [{"text": "gs://" + "prod-runtime-bucket/data"}]}
        tax = {"body": "my tax " + "residency"}
        cases = (
            ("mcp__github__create_issue", bucket, False),
            ("mcp__notion__notion-create-pages", bucket, False),
            ("mcp__jira__createJiraIssue", bucket, False),
            ("mcp__github__get_issue", bucket, True),
            ("mcp__maps__address_lookup", bucket, True),
            ("mcp__claude-code-remote__send_message", bucket, True),
            ("mcp__github__create_issue", tax, False),
            ("mcp__gmail__create_draft", tax, True),
        )
        for name, args, expected in cases:
            with self.subTest(tool=name):
                result = leak_guard.evaluate({"tool_name": name, "tool_input": args}, "codex")
                self.assertEqual(result[0], expected, result)

    def test_published_constants_pass_but_neighbours_do_not(self) -> None:
        for address in leak_rules.PUBLISHED_IPS:
            self.assertEqual(leak_guard.scan_text(f"deny {address}"), set())
        neighbour = ".".join(("168", "63", "129", "17"))
        self.assertIn("public-ipv4", leak_guard.scan_text(f"deny {neighbour}"))


if __name__ == "__main__":
    unittest.main()
