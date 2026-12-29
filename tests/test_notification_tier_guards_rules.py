"""Routing and verdicts for workflow, governance and security changes."""
import unittest

from gates.notification_tier import (
    analyze_codeowners_change,
    analyze_governance_doc_change,
    analyze_security_config_change,
    classify_red_urgency,
    is_deploy_workflow_path,
    is_trusted_action,
    privileged_workflow_reason,
)
from tests.test_notification_tiers import SHA


class WorkflowGuards(unittest.TestCase):
    def test_permissions_must_be_explicit_top_level_and_read_only(self):
        read_only = "name: checks\npermissions: {contents: read}\n"
        self.assertFalse(privileged_workflow_reason(read_only + "token: secrets.GITHUB_TOKEN"))
        for text in (
            "on: push\n",
            "jobs:\n  ci:\n    permissions: {contents: read}\n",
            "permissions: write-all",
            'permissions: {"contents": "write"}',
            read_only + "on: workflow_run",
            read_only + "on: pull_request_target",
            read_only + "runs-on: self-hosted",
            read_only + "environment: staging",
            read_only + "secrets: inherit",
            "permissions: {id-token: write}",
        ):
            with self.subTest(text=text):
                self.assertTrue(privileged_workflow_reason(text))

    def test_check_all_external_refs_even_after_local_actions_and_pinned_images(self):
        local = "- uses: ./actions/check\n"
        digest = "- uses: docker://image@sha256:" + "a" * 64 + "\n"
        pinned = "- uses: actions/checkout@" + SHA + "\n"
        prefix = "permissions: read-all\njobs:\n  ci:\n    steps:\n"

        def privileged(steps):
            return bool(privileged_workflow_reason(prefix + "".join(
                "      " + line for line in steps.splitlines(True)
            )))

        self.assertFalse(privileged(local + digest + pinned))
        for ref in ("docker://image:latest", "actions/checkout@v1", "actions/checkout@" + SHA[:-1]):
            with self.subTest(ref=ref):
                self.assertTrue(privileged(local + digest + pinned + "- uses: " + ref))

    def test_deploy_paths_are_workflow_files(self):
        self.assertTrue(is_deploy_workflow_path(".github/workflows/publish-site.yaml"))
        for path in ("publish-site.yaml", ".github/workflows/ci.yml", ".github/workflows/deploy.txt", ""):
            with self.subTest(path=path):
                self.assertFalse(is_deploy_workflow_path(path))

    def test_action_trust_has_owner_and_repository_boundaries(self):
        rules = [" ", " Vendor/Tool/ ", " TEAM/* "]
        for ref in ("vendor/tool", " team/Other "):
            self.assertTrue(is_trusted_action(ref, rules))
        for ref in ("", "team", "team-other/tool", "vendor/toolbox", "other/tool"):
            with self.subTest(ref=ref):
                self.assertFalse(is_trusted_action(ref, rules))
        self.assertFalse(is_trusted_action("actions/checkout", []))


class GovernanceGuards(unittest.TestCase):
    def test_gitleaks_rules_and_exemptions(self):
        for status, patch, verdict in (
            ("added", "+[[rules]]", "tighten"),
            ("modified", "+[[rules]]", "tighten"),
            ("modified", "+[allowlist]", "loosen"),
            ("modified", "+paths = []", "loosen"),
            ("modified", "-[[rules]]", "loosen"),
            ("removed", "", "loosen"),
        ):
            with self.subTest(status=status, patch=patch):
                self.assertEqual(analyze_security_config_change(".gitleaks.toml", patch, status)[0], verdict)

    def test_pre_commit_only_paired_revision_changes_may_replace_existing_lines(self):
        for patch, verdict in (
            ("+  - id: check", "tighten"),
            ("-  rev: v1\n+  rev: v2", "tighten"),
            ("-rev: v1\n-rev: v2\n+rev: v3", "loosen"),
            ("-rev: v1\n+rev:", "loosen"),
            ("-  - id: check\n+  - id: other", "loosen"),
            ("-  - id: check", "loosen"),
            ("+exclude: docs", "loosen"),
            ("+stages: [manual]", "loosen"),
        ):
            with self.subTest(patch=patch):
                verdict_found, _ = analyze_security_config_change(".pre-commit-config.yaml", patch, "modified")
                self.assertEqual(verdict_found, verdict)

    def test_governance_wording_direction_and_status(self):
        for patch, status, verdict in (
            ("+Review required", "added", "docs"),
            ("-Skip review", "modified", "docs"),
            ("+Skip review", "modified", "loosen"),
            ("-Review required", "modified", "docs"),
            ("-Never merge", "modified", "loosen"),
            ("-Never merge\n+Do not merge", "modified", "docs"),
            ("-Notes", "removed", "loosen"),
        ):
            with self.subTest(patch=patch, status=status):
                self.assertEqual(analyze_governance_doc_change(patch, status)[0], verdict)

    def test_codeowners_needs_both_snapshots(self):
        rule = "/src/ @owner\n"
        self.assertEqual(analyze_codeowners_change(rule, rule + "# notes\n")[0], "noop")
        for base, head in ((None, rule), (rule, None)):
            self.assertEqual(analyze_codeowners_change(base, head)[0], "uncertain")

    def test_codeowners_last_match_keeps_existing_owners(self):
        for broad, new, verdict in (
            ("/src/", "src/app.py", "loosen"),
            ("src", "/src/app.py", "loosen"),
            ("/src", "src/", "loosen"),
            ("/XML/", "XML/schema", "loosen"),
            ("UNIX/", "/UNIX", "loosen"),
            ("src/", "src-old/app.py", "tighten"),
            ("src/*", "src/app.py", "loosen"),
            ("src/app.py", "src/*", "loosen"),
        ):
            with self.subTest(broad=broad, new=new):
                base = f"{broad} @owner\n"
                self.assertEqual(analyze_codeowners_change(base, base + f"{new} @team\n")[0], verdict)
                self.assertEqual(analyze_codeowners_change(base, base + f"{new} @owner @team\n")[0], "tighten")

    def test_deletion_exception_is_per_file(self):
        base = "/old.py @owner\n/current.py @owner\n"
        self.assertEqual(analyze_codeowners_change(base, "", removed_files=["old.py"])[0], "loosen")
        self.assertEqual(analyze_codeowners_change(base, "", removed_files=["/old.py", "current.py"])[0],
                         "tighten")
        self.assertEqual(analyze_codeowners_change("/XML @owner", "", removed_files=["XML"])[0], "tighten")


class UrgencyGuards(unittest.TestCase):
    def test_urgent_categories_win_even_without_a_reason(self):
        for category in (
            "money_trading", "secrets_iam", "production_deploy", "rule_loosening",
            "coordinator_self", "uncertain", "workflow_untrusted_pin", "workflow_unverified_pin",
            "workflow_mixed", "incident", "should_be_red",
        ):
            with self.subTest(category=category):
                self.assertEqual(classify_red_urgency("RED", ["owner_path", category]), "immediate")

    def test_missing_category_or_uncertainty_prevents_batching(self):
        self.assertEqual(classify_red_urgency("RED", ["owner_path"]), "daily_digest")
        self.assertEqual(classify_red_urgency("RED", ["owner_path"], uncertain=True), "immediate")
        self.assertEqual(classify_red_urgency("RED", []), "immediate")
        self.assertEqual(classify_red_urgency("RED", ["workflow_edit"], reason="incident"), "immediate")
