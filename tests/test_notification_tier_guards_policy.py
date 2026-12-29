"""Policy changes must prove that every changed rule is at least as strict."""

import json
import unittest

from gates.notification_tier import analyze_policy_json_change, classify_pr_tier


class PolicyChangeTests(unittest.TestCase):
    def check_change(self, base, head, expected):
        with self.subTest(base=base, head=head):
            verdict, _ = analyze_policy_json_change(base, head)
            self.assertEqual(verdict, expected)

    def check_pair(self, base, head, forward, reverse):
        self.check_change(base, head, forward)
        self.check_change(head, base, reverse)

    def check_order(self, weaker, stronger):
        self.check_pair(weaker, stronger, "tighten", "loosen")
        self.check_change(stronger, stronger.copy(), "noop")

    def check_invalid(self, valid, invalid):
        self.check_pair(valid, invalid, "uncertain", "uncertain")

    def check_default(self, key, value):
        self.check_pair({}, {key: value}, "noop", "noop")

    def test_ranked_rules(self):
        for key, values in (
            ("mode", ("local", "report-only", "enforce")),
            ("ai_review", ("advisory", "block-severe", "required")),
            ("dependabot_major", ("review", "owner")),
            ("merge_deploys_urgency", ("daily_digest", "immediate")),
            ("blocking_severity", ("P0", "P1", "P2", "P3")),
        ):
            for lower, higher in zip(values, values[1:]):
                self.check_order({key: lower}, {key: higher})
            for invalid in (None, "unknown", []):
                self.check_invalid({key: values[0]}, {key: invalid})

    def test_missing_mode_has_no_known_rank(self):
        self.check_invalid({}, {"mode": "enforce"})

    def test_rank_defaults_and_normalization(self):
        for key, default in (
            ("ai_review", "advisory"),
            ("dependabot_major", "review"),
            ("merge_deploys_urgency", "immediate"),
            ("blocking_severity", "P2"),
        ):
            self.check_default(key, default)
        self.check_order({}, {"ai_review": "required"})
        self.check_order({}, {"dependabot_major": "owner"})
        self.check_order({"merge_deploys_urgency": " DAILY_DIGEST "}, {})
        self.check_order({"blocking_severity": "p1"}, {})
        self.check_order({}, {"blocking_severity": "p3"})
        self.check_pair({"blocking_severity": "p1"}, {"blocking_severity": "P1"}, "noop", "noop")

    def test_each_tier_has_its_own_threshold(self):
        key = "blocking_severity_by_tier"
        for tier, default in (("R0", "P1"), ("R1", "P1"), ("R2", "P2")):
            self.check_order({key: {tier: "p1"}}, {key: {tier: "p2"}})
            self.check_change({}, {key: {tier: default}}, "noop")
            self.check_change({}, {key: {tier: "P0"}}, "loosen")
            self.check_order({}, {key: {tier: "P3"}})
            self.check_change({key: {tier: "P3"}}, {key: {}}, "loosen")
            for invalid in ("P4", None, 2):
                self.check_invalid({key: {tier: default}}, {key: {tier: invalid}})

    def test_tier_map_must_be_an_object_with_known_keys(self):
        key = "blocking_severity_by_tier"
        self.check_default(key, {})
        for invalid in ([], "P2", None, {"R3": "P3"}):
            self.check_invalid({}, {key: invalid})
        self.check_invalid({key: {"R1": "P2"}}, {key: "P2"})
        self.check_change({key: {"R1": "P2"}}, {key: {"R2": "P3"}}, "loosen")
        self.check_change({key: {"R0": "P1", "R2": "P2"}},
                          {key: {"R0": "P3", "R2": "P1"}}, "loosen")

    def test_boolean_rules(self):
        for key, default in (
            ("require_owner_approval_on_r2", False),
            ("require_owner_label_for_protected", False),
            ("require_clearing_label_on_r2", True),
            ("block_unresolved_threads", True),
            ("merge_deploys", False),
            ("funds_path_repo", False),
            ("require_review", True),
            ("enabled", True),
            ("oscillation", True),
            ("dependabot_template_exemption", False),
        ):
            strict = key != "dependabot_template_exemption"
            self.check_order({key: not strict}, {key: strict})
            self.check_default(key, default)
            if default == strict:
                self.check_order({key: not strict}, {})
            else:
                self.check_order({}, {key: strict})
            self.check_invalid({key: True}, {key: "false"})
            self.check_invalid({}, {key: None})

    def test_protected_lists_and_exemptions(self):
        protected = ("r2_paths", "owner_paths", "owner_approval_paths", "red_paths", "funds_paths")
        exemptions = ("r0_paths", "dependabot_auto", "agent_dispatch", "ops_dispatch",
                      "ops_toggle", "flake_rerun_jobs", "trusted_actions")
        for key in protected + exemptions:
            one = {key: ["a"]}
            both = {key: ["a", "b"]}
            if key == "owner_approval_paths":
                # A first list can narrow what the gate sends to the Owner, even an empty one.
                for first in ([], ["a"]):
                    self.check_pair({}, {key: first}, "uncertain", "uncertain")
                self.check_order(one, both)
            elif key in protected:
                self.check_order({}, one)
                self.check_order(one, both)
            else:
                self.check_order(one, {})
                self.check_order(both, one)
            if key != "owner_approval_paths":
                self.check_default(key, [])
            self.check_change(both, {key: ["b", "a", "a"]}, "noop")
            self.check_pair(one, {key: ["b"]}, "loosen", "loosen")
            self.check_invalid(one, {key: "a"})
            self.check_invalid({}, {key: None})

    def test_upper_bounds(self):
        for key, default in (
            ("max_r1_diff_lines", 500),
            ("max_evidence_age_hours", 168),
            ("max_flake_reruns", 3),
            ("lease_hours", 12),
            ("same_fingerprint", 3),
            ("max_hours", 72),
            ("max_fix_rounds", 5),
        ):
            self.check_default(key, default)
            self.check_order({key: default + 1}, {})
            self.check_order({}, {key: default - 1})
            self.check_order({key: 2}, {key: 1})
            for invalid in (True, "1", None):
                self.check_invalid({key: 2}, {key: invalid})
            if key != "max_fix_rounds":
                for invalid in (0, -1):
                    self.check_invalid({key: 2}, {key: invalid})
        self.check_order({"lease_hours": 1.5}, {"lease_hours": 1.25})

    def test_zero_fix_rounds_disables_the_cap(self):
        self.check_order({"max_fix_rounds": 0}, {"max_fix_rounds": 1})
        self.check_order({"max_fix_rounds": 0}, {})

    def test_minimum_waits(self):
        for key, default in (("ai_review_wait_minutes", 30), ("ai_review_followup_wait_minutes", 5)):
            self.check_default(key, default)
            self.check_order({}, {key: default + 1})
            self.check_order({key: default - 1}, {})
            self.check_order({key: 0}, {key: 0.5})
            for invalid in (True, "1", None, -1):
                self.check_invalid({key: 2}, {key: invalid})

    def test_nested_blocks(self):
        for key in ("autoland", "stuck"):
            self.check_default(key, {})
            self.check_order({key: {"enabled": False}}, {key: {"enabled": True}})
            self.check_order({}, {key: {"max_hours": 12}})
            self.check_invalid({}, {key: None})
            self.check_invalid({key: {"enabled": True}}, {key: "enabled"})
            self.check_invalid({}, {key: {"unknown": True}})
        self.check_order({"autoland": {"stuck": {"max_hours": 48}}},
                         {"autoland": {"stuck": {"max_hours": 24}}})

    def test_loosening_takes_priority_then_uncertainty(self):
        self.check_change({"mode": "local"}, {"mode": "enforce", "future": 1}, "uncertain")
        self.check_change({}, {"ai_review": "required", "autoland": {"future": 1}}, "uncertain")
        self.check_change({}, {"ai_review": "required", "autoland": {"stuck": {"max_hours": 96}},
                               "future": 1}, "loosen")
        self.check_change({}, {"ai_review": "required", "autoland": {"stuck": {}}}, "tighten")

    def test_later_loosening_cannot_be_masked_by_an_earlier_rule(self):
        for first in (
            {"autoland": None}, {"autoland": {"enabled": True}},
            {"mode": "enforce"}, {"dependabot_major": "owner"},
            {"merge_deploys_urgency": "immediate"}, {"blocking_severity": "P3"},
            {"blocking_severity_by_tier": None}, {"blocking_severity_by_tier": {"R0": "P2"}},
            {"block_unresolved_threads": True}, {"dependabot_template_exemption": False},
            {"owner_paths": None}, {"owner_paths": ["a"]},
            {"agent_dispatch": None}, {"agent_dispatch": []},
            {"max_hours": None}, {"max_hours": 0}, {"max_hours": 24},
            {"ai_review_wait_minutes": 40},
        ):
            self.check_change({}, {**first, "trusted_actions": ["vendor/tool"]}, "loosen")
        key = "blocking_severity_by_tier"
        self.check_change({}, {key: {"R": "P1", "R1": "P0"}}, "loosen")

    def test_unknown_changes_and_non_object_documents(self):
        self.check_change({}, {}, "noop")
        self.check_change({"future": 1}, {"future": 1}, "noop")
        self.check_invalid({"future": 1}, {"future": 2})
        self.check_invalid({}, {"future": None})
        for value in (None, [], True, "policy"):
            self.check_invalid({}, value)

    def test_policy_verdict_routes_to_owner_or_auto_review(self):
        for path in ("governance/policy.json", ".github/governance/autoland.json"):
            for head, tier, category in (
                ({"ai_review": "required"}, "YELLOW", "governance_tighten"),
                ({}, "YELLOW", "governance_tighten"),
                ({"require_review": False}, "RED", "rule_loosening"),
                ({"unknown": True}, "RED", "uncertain"),
            ):
                with self.subTest(path=path, head=head):
                    text = json.dumps(head)
                    file = {"filename": path, "status": "modified", "additions": 1,
                            "deletions": 1, "patch": "@@ -1 +1 @@\n-{}\n+" + text}
                    result = classify_pr_tier(
                        repo="acme/app", pr={}, pol={}, pr_files=[file],
                        base_contents={path: "{}"}, head_contents={path: text},
                    )
                    self.assertEqual(result["tier"], tier)
                    self.assertIn(category, result["categories"])

    def test_tightening_one_policy_cannot_mask_loosening_another(self):
        heads = {
            "governance/policy.json": '{"ai_review":"required"}',
            "governance/autoland.json": '{"max_flake_reruns":4}',
        }
        files = [
            {"filename": path, "status": "modified", "additions": 1, "deletions": 1,
             "patch": "@@ -1 +1 @@\n-{}\n+" + text}
            for path, text in heads.items()
        ]
        for order in (files, files[::-1]):
            with self.subTest(first=order[0]["filename"]):
                result = classify_pr_tier(
                    repo="acme/app", pr={}, pol={}, pr_files=order,
                    base_contents=dict.fromkeys(heads, "{}"), head_contents=heads,
                )
                self.assertEqual(result["tier"], "RED")
                self.assertIn("rule_loosening", result["categories"])
