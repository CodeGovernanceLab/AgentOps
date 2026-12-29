"""Diffs that GitHub leaves out of the file list are computed from the two versions."""
from __future__ import annotations

import unittest

from gates.full_patch import MAX_CHARS, rule_file_contents, with_full_patches


def fill(file, base=None, head=None):
    texts = {"base": base, "head": head}
    return with_full_patches([file], lambda _path, side: texts[side])[0]


class FullPatchTests(unittest.TestCase):
    def test_missing_diff_is_computed(self):
        file = {"filename": "a.py", "status": "modified", "additions": 1, "deletions": 1}
        got = fill(file, "x\ny\n", "x\nz\n")
        self.assertEqual([ln for ln in got["patch"].splitlines() if ln[0] in "+-"], ["-y", "+z"])
        self.assertEqual((got["additions"], got["deletions"]), (1, 1))

    def test_added_and_removed_files(self):
        got = fill({"filename": "a", "status": "added", "additions": 2, "deletions": 0}, None, "x\ny\n")
        self.assertEqual((got["additions"], got["deletions"]), (2, 0))
        got = fill({"filename": "a", "status": "removed", "additions": 0, "deletions": 2}, "x\ny\n", None)
        self.assertEqual((got["additions"], got["deletions"]), (0, 2))

    def test_what_cannot_be_compared_stays_unknown(self):
        file = {"filename": "a", "status": "modified", "additions": 1, "deletions": 1}
        for status, base, head in (("modified", None, "x"), ("modified", "x", None), ("modified", "x", "x"),
                                   ("modified", "x", "y" * MAX_CHARS), ("renamed", "x", "y"), ("added", None, "")):
            with self.subTest(status=status, base=base):
                item = {**file, "status": status}
                self.assertIs(fill(item, base, head), item)
        item = {**file, "additions": 5}
        self.assertIs(fill(item, "x", "y"), item)
        item = {**file, "previous_filename": "b"}
        self.assertIs(fill(item, "x", "y"), item)

    def test_complete_diffs_are_not_read_again(self):
        item = {"filename": "a", "status": "modified", "patch": "+x", "additions": 1, "deletions": 0}
        self.assertIs(fill(item, "x", "y"), item)

    def test_reads_the_rule_files_only(self):
        files = [{"filename": name, "status": status} for name, status in (
            (".github/workflows/a.yml", "modified"), (".github/workflows/b.yml", "added"), ("src/a.py", "modified"),
            ("settings/all.json", "modified"))]
        base, head = rule_file_contents(files, lambda path, side: f"{side}:{path}", "settings/all.json")
        self.assertEqual(sorted(base), [".github/workflows/a.yml", "settings/all.json"])
        self.assertEqual(sorted(head), [".github/workflows/a.yml", ".github/workflows/b.yml", "settings/all.json"])
        self.assertEqual(head["settings/all.json"], "head:settings/all.json")
        self.assertNotIn("settings/all.json", rule_file_contents(files, lambda *_: "")[1])


if __name__ == "__main__":
    unittest.main()
