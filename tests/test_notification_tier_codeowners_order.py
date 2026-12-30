"""Regression tests for last-match-wins CODEOWNERS changes."""
import unittest

from gates.codeowners_change import analyze_codeowners_change, without_stale_rules
from gates.full_patch import rule_file_contents


class StaleRuleTests(unittest.TestCase):
    BASE = "# note\n* @team\n/src/old.py @owner\n/src/kept.py @owner\n/lib/ @owner\n/doc/*.md @owner\n"

    @staticmethod
    def tree(*paths, truncated=False):
        return {"truncated": truncated, "tree": [{"path": p} for p in ("src", "src/kept.py", "lib", "lib/a.py", *paths)]}

    def verdict(self, dropped, *trees):
        head = self.BASE.replace(dropped + " @owner\n", "")
        self.assertNotEqual(head, self.BASE)
        name = ".github/CODEOWNERS"
        texts = {"base": self.BASE, "head": head}
        base, new = rule_file_contents(
            [{"filename": name, "status": "modified"}], lambda path, side: texts[side], read_trees=lambda: list(trees))
        return analyze_codeowners_change(base[name], new[name])[0]

    def test_rule_of_a_missing_file_may_go(self):
        self.assertNotEqual(self.verdict("/src/old.py", self.tree(), self.tree()), "loosen")

    def test_rule_of_an_existing_path_stays_protected(self):
        self.assertEqual(self.verdict("/src/kept.py", self.tree(), self.tree()), "loosen")
        self.assertEqual(self.verdict("/lib/", self.tree(), self.tree()), "loosen")
        for trees in ((self.tree("src/old.py"), self.tree()), (self.tree(), self.tree("src/old.py"))):
            self.assertEqual(self.verdict("/src/old.py", *trees), "loosen")

    def test_patterns_and_unread_trees_stay_protected(self):
        self.assertEqual(self.verdict("/doc/*.md", self.tree(), self.tree()), "loosen")
        for trees in ((), (self.tree(), None), (self.tree(), self.tree(truncated=True)), (self.tree(), {"tree": []})):
            self.assertEqual(self.verdict("/src/old.py", *trees), "loosen")

    def test_stale_rule_that_stays_is_not_a_new_rule(self):
        kept = without_stale_rules(self.BASE, self.BASE, [self.tree()])
        self.assertEqual(kept.splitlines(), self.BASE.splitlines())


class CodeownersOrderTests(unittest.TestCase):
    def test_wildcard_moved_last_drops_specific_owner(self):
        verdict, reasons = analyze_codeowners_change(
            "* @team\n/src/ @owner\n", "/src/ @owner\n* @team\n"
        )
        self.assertEqual(verdict, "loosen")
        self.assertIn("`*`", reasons[0])
        self.assertIn("`/src/`", reasons[0])

    def test_specific_rule_moved_last_adds_owner(self):
        base = "/src/ @team @owner\n* @team\n"
        head = "* @team\n/src/ @team @owner\n"
        self.assertEqual(analyze_codeowners_change(base, head), ("tighten", []))

    def test_specific_rule_moved_last_drops_parent_owner(self):
        base = "/src/lib/ @owner\n/src/ @team\n"
        head = "/src/ @team\n/src/lib/ @owner\n"
        self.assertEqual(analyze_codeowners_change(base, head)[0], "loosen")

    def test_unrelated_paths(self):
        base = "/src/ @team\n/docs/ @owner\n"
        head = "/docs/ @owner\n/src/ @team\n"
        self.assertEqual(analyze_codeowners_change(base, head), ("tighten", []))

    def test_later_rule_retains_all_owners_in_head(self):
        base = "* @team @owner\n/src/ @owner\n"
        head = "/src/ @owner\n* @team @owner\n"
        self.assertEqual(analyze_codeowners_change(base, head), ("tighten", []))

    def test_reorder_compares_both_head_owner_sets(self):
        base = "* @team\n/src/ @owner\n"
        head = "/src/ @owner\n* @team @owner\n"
        self.assertEqual(analyze_codeowners_change(base, head), ("tighten", []))
        head = "/src/ @owner @extra\n* @team @owner\n"
        self.assertEqual(analyze_codeowners_change(base, head)[0], "loosen")

    def test_ownerless_rule_moved_past_multiple_rules(self):
        base = "/src/\n/docs/ @team\n/src/lib/ @owner\n"
        head = "/src/lib/ @owner\n/docs/ @team\n/src/\n"
        self.assertEqual(analyze_codeowners_change(base, head)[0], "loosen")

    def test_duplicate_pattern_in_either_file(self):
        single = "/src/ @owner\n"
        duplicate = "/src/ @team\n" + single
        for base, head in ((single, duplicate), (duplicate, single), (duplicate, duplicate)):
            with self.subTest(base=base, head=head):
                verdict, reasons = analyze_codeowners_change(base, head)
                self.assertEqual(verdict, "uncertain")
                self.assertIn("/src/", reasons[0])

    def test_existing_classifications(self):
        base = "* @team\n"
        for head, expected in (
            (base, "noop"),
            ("* @team @owner\n", "tighten"),
            ("* @owner\n", "loosen"),
            ("", "loosen"),
            (base + "/src/ @owner\n", "loosen"),
        ):
            with self.subTest(head=head):
                self.assertEqual(analyze_codeowners_change(base, head)[0], expected)
