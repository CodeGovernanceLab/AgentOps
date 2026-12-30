"""Integration checks for tier, escalation category and notification delivery."""
import unittest

from gates.notification_tier import classify_pr_tier
from tests.test_notification_tiers import REPO, SHA, SHA2, make_file


CODE = make_file("src/app.py", "+value = 1")
DOC = make_file("README.md", "+Usage")
WORKFLOW = ".github/workflows/ci.yml"
FUNDS = {"repo": "acme/trading-app"}
READ_ONLY = "on: push\npermissions: {contents: read}\njobs:\n  ci:\n    runs-on: ubuntu-latest\n    steps:\n"


def pin_update(action="actions/checkout", *, version=False):
    old = f"      - uses: {action}@{SHA}"
    new = f"      - uses: {action}@{SHA2}"
    patch = f"@@ -7 +7 @@\n-{old}\n+{new}\n"
    base, head = READ_ONLY + old + "\n", READ_ONLY + new + "\n"
    if version:
        patch += "@@ -9 +9 @@\n-          tool-version: 1.0\n+          tool-version: 1.1\n"
        base += "        with:\n          tool-version: 1.0\n"
        head += "        with:\n          tool-version: 1.1\n"
    return make_file(WORKFLOW, patch), {"base_contents": {WORKFLOW: base}, "head_contents": {WORKFLOW: head}}


class TierGuards(unittest.TestCase):
    def check(self, files, tier, *categories, urgency="immediate", uncertain=False, **kwargs):
        kwargs.setdefault("repo", REPO)
        kwargs.setdefault("pr", {})
        kwargs.setdefault("pol", {})
        result = classify_pr_tier(pr_files=files, **kwargs)
        self.assertEqual(result["tier"], tier, result)
        self.assertEqual(result["categories"], sorted(categories), result)
        self.assertEqual(result["urgency"], urgency, result)
        self.assertIs(result["uncertain"], uncertain, result)
        self.assertTrue(result["reasons"])
        return result

    def green(self, files, category="ordinary_code", **kwargs):
        return self.check(files, "GREEN", category, urgency="none", **kwargs)

    def test_file_order_cannot_hide_other_urgent_changes(self):
        files = [
            {},
            make_file("private/check.py", "+check()"),
            make_file("approvals/guide.md", "+Usage"),
            make_file("src/config.py", "-risk_tier = level"),
            make_file("risk/check.py", "+check()"),
            make_file("src/auth.py", "+check()"),
            make_file("src/env.py", "+scope = secrets.API_KEY"),
            make_file("tests/unit.py", "+@unittest.skip"),
            make_file("src/app.py", "+# nosec"),
            make_file("infra/app.py", "+value"),
        ]
        for ordered in (files, files[::-1]):
            self.check(ordered, "RED", "uncertain", "money_trading", "production_deploy",
                       "secrets_iam", "rule_loosening", uncertain=True, pol={"red_paths": ["private"]}, **FUNDS)

    def test_workflow_verdict_cannot_mask_later_iam_file(self):
        iam = make_file("src/cloud.py", "+member = 'a@b.iam.gserviceaccount.com'")
        edit = make_file(WORKFLOW, "+name: checks")
        check = READ_ONLY.replace("on: push", "on: pull_request")
        vendor = READ_ONLY + "      - uses: vendor/tool@" + SHA
        for first, base, head, category in (
            (make_file(WORKFLOW, "-name: checks", "removed"), check, None, "rule_loosening"),
            (edit, READ_ONLY, READ_ONLY + "    environment: production\n", "workflow_edit"),
            (edit, READ_ONLY, None, "uncertain"),
            (edit, None, READ_ONLY, "uncertain"),
            (make_file(WORKFLOW, "+on: push", "added"), None, "on: push", "workflow_edit"),
            (make_file(WORKFLOW, "+      - uses: vendor/tool@" + SHA, "added"), None, vendor, "workflow_edit"),
            (edit, READ_ONLY, vendor, "workflow_untrusted_pin"),
            (make_file(WORKFLOW, "+permissions: read-all", "added"), None, "permissions: read-all", "workflow_routine"),
        ):
            with self.subTest(category=category, head=head):
                self.check([first, iam], "RED", category, "secrets_iam", uncertain=category == "uncertain",
                           base_contents={WORKFLOW: base}, head_contents={WORKFLOW: head})
        for version in (False, True):
            pin, texts = pin_update(version=version)
            self.check([pin, iam], "RED", "workflow_untrusted_pin", "secrets_iam",
                       verify_sha_targets_fn=lambda targets: (False, ""), **texts)

    def test_governance_change_cannot_mask_later_deploy(self):
        deploy = make_file("infra/app.py", "+value")
        for first, category in (
            (make_file("AGENTS.md", "-Usage", "removed"), "rule_loosening"),
            (make_file("AGENTS.md", "+Usage"), "governance_docs"),
            (make_file("governance/policy.json", "+{}", "added"), "uncertain"),
            (make_file("governance/policy.json", "+{}"), "uncertain"),
            (make_file("CODEOWNERS", "+# notes"), "uncertain"),
            (make_file(".gitleaks.toml", "+[[rules]]"), "governance_tighten"),
            (make_file("governance/merge_gate.py", "+check()"), "governance_tighten"),
            (make_file("gates/check.py", "+check()"), "governance_code"),
        ):
            with self.subTest(first=first):
                self.check([first, deploy], "RED", category, "production_deploy",
                           uncertain=category == "uncertain", allowlisted_gate_sync_ok=True, **FUNDS)

    def test_count_mismatch_in_either_direction_is_uncertain(self):
        self.check([CODE, DOC], "RED", "ordinary_code", "ordinary_docs", "uncertain",
                   uncertain=True, pr={"changed_files": 1})
        self.green([CODE], pr={"changed_files": "1"})

    def test_default_autofix_identity_still_counts_with_custom_authors(self):
        pr = {"user": {"login": "agentops-autofix[bot]", "type": "Bot"}}
        self.check([make_file("risk/check.py", "+check()")], "RED", "money_trading",
                   pr=pr, pol={"unattended_authors": ["helper"]})

    def test_governance_rename_and_new_policy_cannot_use_tightening_exception(self):
        self.check([make_file("AGENTS.md", "+Usage", "modified", "old.md")],
                   "RED", "rule_loosening")
        path = "governance/policy.json"
        # A stale base snapshot must not turn a new policy into a no-op.
        self.check([make_file(path, "+{}", "added")], "RED", "uncertain", uncertain=True,
                   base_contents={path: "{}"}, head_contents={path: "{}"})

    def test_added_workflow_trust_is_checked_at_repository_level(self):
        for ref in ("vendor/tool@" + SHA, "vendor/tool/step@" + SHA, "./actions/check@local"):
            with self.subTest(ref=ref):
                head = READ_ONLY + f"      - uses: {ref}\n"
                self.check([make_file(WORKFLOW, "+      - uses: " + ref, "added")],
                           "YELLOW", "workflow_routine", head_contents={WORKFLOW: head},
                           pol={"trusted_actions": ["vendor/tool"]})

    def test_missing_or_truncated_file_list(self):
        for files in (None, [], (CODE,)):
            with self.subTest(files=files):
                result = self.check(files, "RED", "uncertain", uncertain=True,
                                    pr={"labels": ["ai-fix"]})
                self.assertTrue(result["unattended"])
                self.assertTrue(result["unattended_signals"])
        self.check([CODE], "RED", "ordinary_code", "uncertain",
                   uncertain=True, pr={"changed_files": 2})
        for count in (0, 1, None):
            self.green([CODE], pr={"changed_files": count})

    def test_missing_filename_and_incomplete_patch(self):
        incomplete = self.check([{}, dict(CODE, filename="")], "RED", "uncertain", uncertain=True)
        self.assertEqual(len(incomplete["reasons"]), 1)
        for changes in ({"patch": None}, {"additions": 2}, {"deletions": 1}):
            self.check([dict(CODE, **changes)], "RED", "ordinary_code", "uncertain", uncertain=True)
        self.green([CODE])
        # Of a deleted file only the path counts, except where trading rules read the removed lines.
        gone = dict(CODE, status="removed", additions=0, deletions=90000, patch=None)
        self.green([gone])
        self.check([gone], "RED", "ordinary_code", "uncertain", uncertain=True, pol={"funds_path_repo": True})
        self.check([dict(gone, filename=".gitleaks.toml")], "RED", "rule_loosening")
        self.check([dict(DOC, patch="")], "RED", "coordinator_self", "ordinary_docs",
                   "uncertain", uncertain=True, is_coordinator_repo=True)

    def test_repo_rules_and_downgrade_boundaries(self):
        deploy = {"merge_deploys": True}
        site = dict(deploy, merge_deploys_urgency=" DAILY_DIGEST ")
        self.green([CODE])
        self.check([CODE], "RED", "ordinary_code", "coordinator_self", is_coordinator_repo=True)
        self.check([CODE], "RED", "ordinary_code", "production_deploy", pol=deploy)
        self.check([CODE], "RED", "ordinary_code", "static_site_deploy", pol=site, urgency="daily_digest")
        self.check([CODE], "RED", "ordinary_code", "production_deploy", pol=dict(site, funds_path_repo=True))
        self.green([DOC], "ordinary_docs")
        self.check([DOC], "YELLOW", "ordinary_docs", "docs_only_downgrade", pol=site)
        test = make_file("tests/test_app.py", "+assert ready")
        self.check([test], "YELLOW", "ordinary_code", "tests_only_downgrade", pol=deploy)
        self.check([test, DOC], "RED", "ordinary_code", "ordinary_docs", "production_deploy", pol=deploy)
        # A deploy file can have the same category as the repo. It must still block downgrade.
        self.check([make_file("docs/infra/guide.md", "+Usage")], "RED", "production_deploy", pol=deploy, **FUNDS)

    def test_funds_guard_distinguishes_missing_proof_from_known_actor(self):
        pr = {"head": {"ref": "topic", "sha": SHA}}
        push = {"activity_type": "push", "ref": "refs/heads/topic", "after": SHA,
                "timestamp": "2026-01-01T00:00:00Z", "actor": {"type": "User", "login": "owner"}}
        files = [make_file("risk/check.py", "+check()")]
        for activity in (None, [dict(push, ref="refs/heads/other")], [dict(push, actor=None)]):
            with self.subTest(activity=activity):
                self.check(files, "RED", "money_trading", uncertain=True, pr=pr, push_activity=activity)
        self.check(files, "RED", "money_trading", pr=pr, push_activity=[push])
        verified = self.green(files, pr=pr, push_activity=[push], owner_login="owner")
        self.assertTrue(verified["supervision_proof"]["verified"])
        unattended = self.check(files, "RED", "money_trading", pr=dict(pr, labels=["ai-fix"]),
                                push_activity=[push], owner_login="owner")
        self.assertTrue(unattended["unattended"])
        self.assertTrue(unattended["supervision_proof"]["verified"])
        for key in ("funds_paths", "unattended_funds_deny_paths"):
            pol = {key: ["src/"]}
            self.check([CODE], "RED", "money_trading", uncertain=True, pol=pol)
            self.green([make_file("src/app.md", "+Usage")], "ordinary_docs", pol=pol)
        self.assertIsNone(self.green([CODE])["supervision_proof"])

    def test_custom_paths_include_previous_name_and_directory_boundary(self):
        renamed = make_file("src/app.py", "+value", "renamed", "private/app.py")
        outside = make_file("privateer/app.py", "+value")
        for key in ("red_paths", "_owner_approval_paths"):
            with self.subTest(key=key):
                pol = {key: ["private/"]}
                self.check([renamed], "RED", "money_trading", pol=pol)
                self.green([outside], pol=pol)
        pol = {"owner_paths": ["private"]}
        self.check([renamed], "RED", "owner_path", "ordinary_code", urgency="daily_digest", pol=pol)
        self.green([outside], pol=pol)
        self.check([make_file("private/app.py", "+risk_tier = level")], "RED",
                   "owner_path", "money_trading", pol=pol, **FUNDS)

    def test_money_paths_including_rename_out(self):
        for category, path in (
            ("money_trading", "approvals/guide.md"),
            ("money_trading", "src/ownerApprovalRecord.py"),
            ("production_deploy", "infra/app.py"),
            ("secrets_iam", "src/auth.py"),
        ):
            with self.subTest(path=path):
                files = [make_file(path, "+check(value)")], [make_file("src/app.py", "+value", "renamed", path)]
                for changed in files:
                    self.check(changed, "RED", category, **FUNDS)
                    self.green(changed, "ordinary_docs" if path.endswith(".md") and changed is files[0] else "ordinary_code")
        self.green([make_file("src/app.py", "+value", "renamed", "src/old.py")], **FUNDS)

    def test_money_lines_in_both_directions_but_not_documentation(self):
        for line, category in (("risk_tier = level", "money_trading"),
                               ("scope = secrets.API_KEY", "secrets_iam")):
            for sign in ("+", "-"):
                with self.subTest(line=line, sign=sign):
                    patch = sign + line
                    self.check([make_file("src/app.py", patch)], "RED", category, **FUNDS)
                    self.green([make_file("src/app.py", patch)])
                    self.green([make_file("src/app.md", patch)], "ordinary_docs", **FUNDS)
                    self.check([make_file("src/app.md", patch, "renamed", "src/app.py")],
                               "RED", category, **FUNDS)

    def test_added_skips_and_bypasses(self):
        for path, line in (("tests/unit.py", "@unittest.skip"), ("src/app.py", "# nosec")):
            with self.subTest(path=path):
                self.check([make_file(path, "+" + line)], "RED", "rule_loosening")
                self.green([make_file(path, "-" + line)])
        self.green([make_file("src/app.py", "+@unittest.skip")])
        self.green([make_file("guide.md", "+# nosec")], "ordinary_docs")

    def test_missing_or_changed_workflow(self):
        edit = make_file(WORKFLOW, "+name: checks")
        self.check([edit], "RED", "uncertain", uncertain=True)
        self.check([edit], "RED", "workflow_edit", urgency="daily_digest", pol={"auto_workflows": False},
                   base_contents={WORKFLOW: READ_ONLY}, head_contents={WORKFLOW: READ_ONLY + "      - run: echo"})
        removed = make_file(WORKFLOW, "-name: checks", "removed")
        self.check([removed], "RED", "uncertain", uncertain=True)
        for trigger, tier, category in (("push", "YELLOW", "workflow_routine"), ("pull_request", "RED", "rule_loosening")):
            base = {WORKFLOW: READ_ONLY.replace("on: push", "on: " + trigger)}
            self.check([removed], tier, category, base_contents=base)

    def test_pin_trust_and_target_verification(self):
        pin, texts = pin_update("vendor/tool")
        self.check([pin], "YELLOW", "workflow_routine", **texts)
        self.check([pin], "YELLOW", "trusted_action_sha_pin", pol={"trusted_actions": ["vendor/tool"]}, **texts)
        for version, category in ((False, "trusted_action_sha_pin"), (True, "workflow_routine")):
            with self.subTest(version=version):
                pin, texts = pin_update(version=version)

                def reject(targets):
                    self.assertEqual(targets, [("actions/checkout", SHA2)])
                    return False, ""

                self.check([pin], "RED", "workflow_untrusted_pin", verify_sha_targets_fn=reject, **texts)
                self.check([pin, CODE], "YELLOW", category, "ordinary_code",
                           verify_sha_targets_fn=lambda targets: (True, ""), **texts)

    def test_added_workflow_privileges_and_action_trust(self):
        for ref, allowed in (
            ("actions/checkout@" + SHA, True),
            ("vendor/tool@" + SHA, False),
            ("vendor/tool/step@" + SHA, False),
            ("actions/checkout@v1", False),
            ("./local/action", True),
            ("docker://image@sha256:" + "a" * 64, False),
        ):
            with self.subTest(ref=ref):
                head = READ_ONLY + f"      - uses: {ref}\n"
                added = make_file(WORKFLOW, "".join("+" + line for line in head.splitlines(True)), "added")
                if allowed:
                    self.check([added], "YELLOW", "workflow_routine", head_contents={WORKFLOW: head})
                else:
                    self.check([added], "RED", "workflow_edit", urgency="daily_digest",
                               head_contents={WORKFLOW: head})

    def test_governance_docs_and_removals(self):
        self.check([make_file("AGENTS.md", "+Usage", "added")], "YELLOW", "governance_docs")
        self.check([make_file("AGENTS.md", "-Never push")], "RED", "rule_loosening")
        self.check([make_file("AGENTS.md", "-Never push\n+Do not push")], "YELLOW", "governance_docs")
        self.check([make_file("AGENTS.md", "-Tests are required")], "YELLOW", "governance_docs")
        self.check([make_file("AGENTS.md", "-Usage", "removed")], "RED", "rule_loosening")
        self.check([make_file("README.md", "+Usage", "renamed", "AGENTS.md")], "RED", "rule_loosening")

    def test_policy_verdicts_and_missing_content(self):
        path = "governance/policy.json"
        strict, relaxed = '{"mode":"enforce"}', '{"mode":"report-only"}'
        for old, new, status, tier, category in (
            (relaxed, strict, "modified", "YELLOW", "governance_tighten"),
            (strict, strict, "modified", "YELLOW", "governance_tighten"),
            (strict, relaxed, "modified", "RED", "rule_loosening"),
            (None, strict, "modified", "RED", "uncertain"),
            (strict, "{", "modified", "RED", "uncertain"),
            (None, strict, "added", "RED", "uncertain"),
        ):
            with self.subTest(old=old, new=new, status=status):
                file = make_file(path, f"-{old}\n+{new}" if old else f"+{new}", status)
                self.check([file], tier, category, uncertain=category == "uncertain",
                           base_contents={path: old}, head_contents={path: new})

    def test_codeowners_verdicts_and_same_pr_deletion(self):
        path = ".github/CODEOWNERS"
        base = {path: "/src/app.py @owner\n"}
        change = make_file(path, "-/src/app.py @owner")
        self.check([change], "RED", "uncertain", uncertain=True, base_contents=base)
        for new in (base[path], "/src/app.py @owner @team\n"):
            self.check([make_file(path, "+# update")], "YELLOW", "governance_tighten",
                       base_contents=base, head_contents={path: new})
        revisions = {"base_contents": base, "head_contents": {path: ""}}
        self.check([change], "RED", "rule_loosening", **revisions)
        self.check([change, CODE], "RED", "rule_loosening", "ordinary_code", **revisions)
        removed = make_file("src/app.py", "-value", "removed")
        self.check([change, removed], "YELLOW", "governance_tighten", "ordinary_code", **revisions)

    def test_security_config_and_gate_sync_exceptions(self):
        self.check([make_file(".gitleaks.toml", "+[[rules]]")], "YELLOW", "governance_tighten")
        self.check([make_file(".gitleaks.toml", "+[allowlist]")], "RED", "rule_loosening")
        for path in ("governance/merge_gate.py", "governance/tests/test_merge_gate_sync.py"):
            with self.subTest(path=path):
                files = [make_file(path, "+check()")]
                self.check(files, "RED", "governance_code", urgency="daily_digest")
                self.check(files, "YELLOW", "governance_tighten", allowlisted_gate_sync_ok=True)
        self.check([make_file("gates/check.py", "+check()")], "RED", "governance_code",
                   urgency="daily_digest", allowlisted_gate_sync_ok=True)

    def test_dependabot_policy_and_pin_downgrade(self):
        owner = {"dependabot_major": "owner"}
        self.green([CODE], pol=owner)
        self.green([CODE], dependabot_kind="major")
        for kind in ("patch", "minor"):
            self.green([CODE], "dependabot_patch_minor", pol=owner, dependabot_kind=kind)
        for kind, pol in (("major", owner), ("minor", dict(owner, dependabot_auto=["patch"]))):
            self.check([CODE], "RED", "dependabot_major", "ordinary_code", urgency="daily_digest",
                       dependabot_kind=kind, pol=pol)
        pin, texts = pin_update()
        for kind in ("patch", "minor"):
            self.check([pin], "GREEN", "trusted_action_sha_pin", "dependabot_patch_minor",
                       urgency="none", dependabot_kind=kind, **texts)
        for pol in ({"funds_path_repo": True}, {"dependabot_auto": []}):
            self.check([pin], "YELLOW", "trusted_action_sha_pin", pol=pol,
                       dependabot_kind="patch", **texts)

    def test_only_owner_exclusive_risk_failure_escalates_green(self):
        desc = "needs owner-approved"

        def risk(state, description):
            return {"risk-gate": {"state": state, "description": description}}

        failure = risk("failure", desc)
        self.check([CODE], "RED", "ordinary_code", "risk_gate_owner",
                   urgency="daily_digest", statuses=failure)
        for status in (risk("success", desc), risk("", desc), risk("failure", None),
                       risk("failure", desc + " or agent-approved")):
            self.green([CODE], statuses=status)
        self.check([make_file("AGENTS.md", "+Usage")], "YELLOW", "governance_docs", statuses=failure)
