"""How Autoland policy layers combine."""

import unittest

from gates.policy_layers import ADDITIVE_OWNER_LISTS, merge_layers

DEFAULTS = {"enabled": True, "require_review": True, "stuck": {"max_hours": 72, "oscillation": True},
            "dependabot_auto": ["patch"], **{key: [] for key in ADDITIVE_OWNER_LISTS}}


def merge(repo, *owner, **kw):
    return merge_layers(DEFAULTS, [{}, repo, *owner], 2, **kw)


class PolicyLayersTests(unittest.TestCase):
    def test_owner_override_keeps_what_the_repository_lists(self):
        for key in ADDITIVE_OWNER_LISTS:
            with self.subTest(key=key):
                self.assertEqual(merge({key: ["a", "b"]}, {key: ["c", "a"]})[key], ["a", "b", "c"])

    def test_both_owner_layers_add_and_an_empty_list_clears(self):
        self.assertEqual(merge({"ops_dispatch": ["a"]}, {"ops_dispatch": ["b"]}, {"ops_dispatch": ["c"]})["ops_dispatch"],
                         ["a", "b", "c"])
        self.assertEqual(merge({"ops_dispatch": ["a"]}, {"ops_dispatch": []})["ops_dispatch"], [])

    def test_a_repository_still_replaces_organization_lists(self):
        merged = merge_layers(DEFAULTS, [{"ops_dispatch": ["org"]}, {"ops_dispatch": ["repo"]}], 2)
        self.assertEqual(merged["ops_dispatch"], ["repo"])

    def test_other_values_are_replaced_and_nested_objects_updated(self):
        merged = merge({"dependabot_auto": ["patch", "minor"]}, {"dependabot_auto": ["patch"], "enabled": False, "stuck": {"max_hours": 1}})
        self.assertEqual((merged["dependabot_auto"], merged["enabled"]), (["patch"], False))
        self.assertEqual(merged["stuck"], {"max_hours": 1, "oscillation": True})

    def test_only_owner_layers_change_required_review(self):
        self.assertTrue(merge({"require_review": False})["require_review"])
        self.assertFalse(merge({}, {"require_review": False})["require_review"])

    def test_inputs_are_not_changed_and_strict_rejects_bad_layers(self):
        repo, owner = {"ops_dispatch": ["a"]}, {"ops_dispatch": ["b"]}
        merge(repo, owner)
        self.assertEqual((repo, owner, DEFAULTS["ops_dispatch"]), ({"ops_dispatch": ["a"]}, {"ops_dispatch": ["b"]}, []))
        with self.assertRaises(ValueError):
            merge("bad", strict=True)


if __name__ == "__main__":
    unittest.main()
