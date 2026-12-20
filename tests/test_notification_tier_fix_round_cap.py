"""Autoland reads max_fix_rounds with int(), so any value below 1 turns the cap off."""
import unittest

from gates.notification_tier import analyze_policy_json_change


def rounds(value):
    return {"autoland": {"stuck": {"max_fix_rounds": value}}}


class FixRoundCap(unittest.TestCase):
    def test_fraction_below_one_disables_the_cap_and_is_a_loosening(self):
        for base in ({}, rounds(5), rounds(1)):
            for value in (0.5, 0.99, -0.5, 0.0):
                with self.subTest(base=base, value=value):
                    self.assertEqual(analyze_policy_json_change(base, rounds(value))[0], "loosen")

    def test_restoring_a_cap_from_a_disabled_value_is_a_tightening(self):
        for value in (0, 0.5):
            with self.subTest(value=value):
                self.assertEqual(analyze_policy_json_change(rounds(value), rounds(5))[0], "tighten")

    def test_whole_and_larger_values_keep_their_meaning(self):
        self.assertEqual(analyze_policy_json_change(rounds(5), rounds(3))[0], "tighten")
        self.assertEqual(analyze_policy_json_change(rounds(3), rounds(5))[0], "loosen")
        self.assertEqual(analyze_policy_json_change(rounds(5), rounds(1.5))[0], "tighten")
        self.assertEqual(analyze_policy_json_change(rounds(0), rounds(0.5))[0], "noop")


if __name__ == "__main__":
    unittest.main()
