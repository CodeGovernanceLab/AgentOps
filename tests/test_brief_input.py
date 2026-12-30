"""Tests for what an outside model sees of a diff and for the local brief."""

from __future__ import annotations

import unittest

from gates.brief_input import MAX_PATCH_CHARS, MAX_TOTAL_CHARS, diff_excerpt, local_brief, redact


class BriefInputTests(unittest.TestCase):
    def test_redact_removes_identifiers_and_keeps_code(self) -> None:
        ip = ".".join(("93", "184", "216", "34"))
        hidden = {
            "token = " + "sample-value": "sample-value",
            "key " + "ghp_" + "a1" * 12: "a1a1",
            f"host {ip}:443": ip,
            "mail someone@example.org now": "someone",
            "account " + "0123456789abcdef" * 2: "0123456789abcdef",
            "sub 01234567-89ab-cdef-0123-456789abcdef": "89ab-cdef",
            "projects/123456789/locations": "123456789",
            "gs://" + "real-bucket/data": "real-bucket",
            "phone 13800" + "138000.": "138000",
            "-----BEGIN PRIVATE KEY" + "-----\nMIIabc\n": "MIIabc",
        }
        for text, secret in hidden.items():
            with self.subTest(text=text):
                self.assertNotIn(secret, redact(text))
        sha = "uses: actions/checkout@" + "3d3c42e5" * 5
        for text in (sha, "timeout = 1800", "version 1.24.3", "if token is None:"):
            self.assertEqual(redact(text), text)

    def test_identifier_at_the_cut_is_not_left_in_part(self) -> None:
        patch = "x" * (MAX_PATCH_CHARS - 10) + " 0123456789abcdef0123456789abcdef"
        self.assertNotIn("01234", diff_excerpt([{"filename": "a.py", "patch": patch}]))

    def test_excerpt_is_bounded(self) -> None:
        files = [{"filename": f"f{i}.py", "patch": "+ code\n" * 1000} for i in range(30)]
        self.assertLessEqual(len(diff_excerpt(files)), MAX_TOTAL_CHARS + 30)
        self.assertEqual(diff_excerpt([]), "")

    def test_local_brief_names_the_kinds_of_files(self) -> None:
        files = [{"filename": name} for name in (".github/workflows/a.yml", "src/a.py", "src/b.py", "README.md", "tests/test_a.py")]
        brief = local_brief(files, zh=True)
        self.assertTrue(brief.startswith("改动了程序代码、"), brief)
        self.assertIn("等，共 5 个文件", brief)
        self.assertEqual(local_brief(files, zh=False), "")
        self.assertEqual(local_brief([], zh=True), "")


if __name__ == "__main__":
    unittest.main()
