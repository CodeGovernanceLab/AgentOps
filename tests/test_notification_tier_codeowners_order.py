"""Regression tests for last-match-wins CODEOWNERS changes."""
import unittest

from gates.notification_tier import analyze_codeowners_change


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
