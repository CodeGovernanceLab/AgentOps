"""Guard workflow pin exceptions and the paths and diff lines that override them."""

import unittest

from gates.notification_tier import (
    analyze_governance_doc_change,
    classify_pr_tier,
    is_deploy_workflow_content,
    is_deploy_workflow_path,
    is_protected_path,
    is_real_workflow_uses_line,
    is_workflow_version_bump_patch,
    matches_unattended_funds_deny_list,
    parse_pure_workflow_sha_patch,
    privileged_workflow_reason,
)

OLD = "a" * 40
NEW = "b" * 40
STEPS = ["jobs:", "  build:", "    steps:"]
STEP = "      - uses: actions/checkout@"
CI = ".github/workflows/ci.yml"


def replacement(old, new, line=1):
    return f"@@ -{line} +{line} @@\n-{old}\n+{new}"


def classify(path, patch, adds=1, dels=0, *, status="modified", head=None, **kwargs):
    file = {"filename": path, "status": status, "patch": patch, "additions": adds, "deletions": dels}
    return classify_pr_tier(repo="acme/app", pr={}, pol={}, pr_files=[file],
                            head_contents={path: head}, **kwargs)


class WorkflowPositionTests(unittest.TestCase):
    def check_position(self, lines, expected):
        with self.subTest(lines=lines):
            ok, _ = is_real_workflow_uses_line(lines, len(lines) - 1)
            self.assertIs(ok, expected)

    def test_list_step_named_step_and_reusable_job(self):
        self.check_position(["jobs:", " XML:", "  steps:", "   - uses: actions/build@" + NEW], True)
        self.check_position(STEPS + ["", "# note", STEP + NEW], True)
        self.check_position(STEPS + ["      - name: Build", "        uses: actions/build@" + NEW], True)
        self.check_position(["jobs:", "  lint:", "    uses: actions/ci/.github/workflows/lint.yml@" + NEW], True)

    def test_out_of_bounds(self):
        lines = STEPS + [STEP + NEW]
        for index in (-1, len(lines), len(lines) + 1):
            with self.subTest(index=index):
                self.assertIs(is_real_workflow_uses_line(lines, index)[0], False)

    def test_step_ancestors_must_be_job_and_steps_mappings(self):
        for parents in (
            ["jobs:", "  - build:", "    steps:"],
            ["- jobs:", "  build:", "    steps:"],
            ["other:", "  build:", "    steps:"],
            ["jobs:", "  build:", "    - steps:"],
            ["jobs:", "  build:", "    env:"],
            ["jobs:", "  build:", "    invalid"],
            ["jobs:", "  build:"],
            ["root:"] + ["  " + line for line in STEPS],
        ):
            self.check_position(parents + ["        - uses: actions/build@" + NEW], False)
            self.check_position(parents + ["        - name: Build", "          uses: actions/build@" + NEW], False)

    def test_plain_uses_requires_a_step_or_job(self):
        uses = "        uses: actions/build@" + NEW
        for key in ("run", "with", "env"):
            self.check_position(STEPS + [f"      - {key}:", uses], False)
        self.check_position(STEPS + ["      name: Build", uses], False)
        self.check_position(STEPS + [uses], False)
        for key in ("run", "with", "env", "outputs", "defaults", "services", "strategy"):
            self.check_position(["jobs:", f"  {key}:", uses], False)
        for parent in (["jobs:", "  - build:"], ["steps:", "  build:"], ["- jobs:", "  build:"]):
            self.check_position(parent + [uses], False)


class WorkflowPatchTests(unittest.TestCase):
    def check_both(self, patch, lines, expected, targets=()):
        for parse in (parse_pure_workflow_sha_patch, is_workflow_version_bump_patch):
            with self.subTest(parser=parse.__name__, patch=patch, lines=lines):
                ok, pairs, _ = parse(patch, lines)
                self.assertIs(ok, expected)
                self.assertEqual(pairs, list(targets))

    def test_step_named_step_and_reusable_job_pins(self):
        for parents, prefix, repo in (
            (STEPS, STEP, "actions/checkout"),
            (STEPS + ["      - name: Cache"], "        uses: actions/cache/restore@", "actions/cache"),
            (["jobs:", "  test:"], "    uses: github/ci/.github/workflows/test.yaml@", "github/ci"),
        ):
            old, new = prefix + OLD + " # v1.0", prefix + NEW + " # v2.0"
            patch = replacement(old, new, len(parents) + 1)
            self.check_both(patch, parents + [new], True, [(repo, NEW)])
            self.check_both(patch + "\n+        with: {}", parents + [new, "        with: {}"], False)

    def test_preserve_target_order_across_context_and_hunks(self):
        cache = "      - uses: actions/cache@"
        lines = STEPS + [STEP + NEW, cache + NEW, "      - run: test", STEP + OLD]
        patch = (f"@@ -3,3 +3,3 @@\n     steps:\n-{STEP}{OLD}\n-{cache}{OLD}\n+{STEP}{NEW}\n+{cache}{NEW}"
                 f"\n@@ -7 +7 @@\n-{STEP}{NEW}\n+{STEP}{OLD}")
        self.check_both(patch, lines, True, [("actions/checkout", NEW), ("actions/cache", NEW),
                                             ("actions/checkout", OLD)])
        result = classify(CI, patch, 3, 3, head="\n".join(lines))
        self.assertEqual(result["tier"], "YELLOW")
        self.assertIn("trusted_action_sha_pin", result["categories"])

    def test_line_numbers_track_both_additions_and_context(self):
        old, new = STEP + OLD, STEP + NEW
        lines = STEPS + [new, "      - run: test", new]
        patch = f"@@ -4,3 +4,3 @@\n-{old}\n+{new}\n       - run: test\n-{old}\n+{new}"
        self.check_both(patch, lines, True, [("actions/checkout", NEW)] * 2)
        self.check_both(patch, lines[:-1], False)
        self.check_both(replacement(old, new, 2), STEPS + [new], False)

    def test_reject_changed_reference_format_or_non_version_comment(self):
        old, new = STEP + OLD, STEP + NEW
        for before, after in (
            (old, " " + new),
            (old, new.replace("checkout", "cache")),
            (old, new.replace("checkout", "checkout/path")),
            (old, new[:-1]),
            (old, STEP + "v2"),
            (STEP + "v1", new),
            (old, old),
            (old + " # v1", old + " # v2"),
            (old + " # run this", new),
            (old, new + " # skip this"),
            ("      # " + old, "      # " + new),
            (f'      - run: echo "uses: actions/checkout@{OLD}"',
             f'      - run: echo "uses: actions/checkout@{NEW}"'),
        ):
            self.check_both(replacement(before, after, 4), STEPS + [after], False)

    def test_reject_uses_inside_script_or_input(self):
        for parent in ("      - run: |", "      - run: >", "      - with:", "      - env:"):
            for prefix in ("          uses: actions/checkout@", "          - uses: actions/checkout@"):
                patch = replacement(prefix + OLD, prefix + NEW, 5)
                self.check_both(patch, STEPS + [parent, prefix + NEW], False)

    def test_missing_inputs_and_malformed_patch(self):
        old, new = STEP + OLD, STEP + NEW
        patch = replacement(old, new, 4)
        for lines in (None, []):
            self.check_both(patch, lines, False)
        self.assertIs(parse_pure_workflow_sha_patch(patch, tuple(STEPS + [new]))[0], False)
        for bad in (None, "", " ", f"-{old}\n+{new}", "@@ -1 +1 @@\n jobs:", "@@ invalid @@\n-" + old + "\n+" + new,
                    f"@@ -4 +4 @@\n-{old}", f"@@ -4 +4 @@\n+{new}", patch + "\n@@ broken",
                    patch + "\n\\ No newline at end of file",
                    f"@@ -4 +4 @@\n-{old}\n\\ No newline at end of file\n+{new}"):
            self.check_both(bad, STEPS + [new], False)

    def test_context_without_a_hunk_header_cannot_locate_a_job(self):
        prefix = "    uses: github/ci/.github/workflows/test.yml@"
        patch = f" jobs:\n   build:\n-{prefix}{OLD}\n+{prefix}{NEW}"
        self.check_both(patch, ["jobs:", "  build:", prefix + NEW], False)

    def test_reject_extra_changes_at_each_block_boundary(self):
        old, new = STEP + OLD, STEP + NEW
        valid = replacement(old, new, 4)
        for before, after in (("run: test", "run: other"), ("with: {}", "with: {flag: yes}"),
                              ("permissions: read-all", "permissions: write-all"), ("# old", "# new")):
            extra = replacement(before, after, 5)
            self.check_both(valid + "\n" + extra, STEPS + [new, after], False)
            self.check_both(extra + "\n" + valid, STEPS + [new, after], False)
            self.check_both(valid + f"\n-{before}\n+{after}", STEPS + [new, after], False)
            result = classify(CI, valid + "\n" + extra, 2, 2, head="\n".join(STEPS + [new, after]))
            self.assertEqual(result["tier"], "RED")
        for boundary in ("\n context\n", "\n", "\n@@ -5 +5 @@\n"):
            self.check_both(f"@@ -4 +4 @@\n-{old}\n+bad{boundary}-{old}\n+{new}", STEPS + ["bad", new], False)
        trailing_edit = valid + "\n context\n\\ No newline at end of file\n@@ -6 +6 @@\n-old\n+extra"
        self.check_both(trailing_edit, STEPS + [new, "context", "extra"], False)
        for tail in ("-extra", "+extra"):
            self.check_both(valid + "\n context\n" + tail, STEPS + [new, "context"], False)

    def test_valid_first_pin_cannot_hide_a_second_invalid_one(self):
        old, new = STEP + OLD, STEP + NEW
        for before, after in ((old, new.replace("checkout", "cache")), (old, old),
                              (old, new + " # not a version")):
            patch = f"@@ -4,2 +4,2 @@\n-{old}\n-{before}\n+{new}\n+{after}"
            self.check_both(patch, STEPS + [new, after], False)
        patch = f"@@ -4,2 +4,2 @@\n-{old}\n+{new}\n-{old}\n+{new}"
        self.check_both(patch, STEPS + [new, new], True, [("actions/checkout", NEW)] * 2)
        patch = replacement("version: 1", "version: 2") + "\n" + replacement(old, new, 4)
        self.assertEqual(is_workflow_version_bump_patch(patch)[:2], (False, []))

    def test_mix_trusted_and_untrusted_actions(self):
        other = "      - uses: vendor/tool@"
        lines = STEPS + [STEP + NEW, other + NEW]
        patch = f"@@ -4,2 +4,2 @@\n-{STEP}{OLD}\n-{other}{OLD}\n+{STEP}{NEW}\n+{other}{NEW}"
        targets = [("actions/checkout", NEW), ("vendor/tool", NEW)]
        self.assertEqual(parse_pure_workflow_sha_patch(patch, lines)[:2], (True, targets))
        self.assertEqual(is_workflow_version_bump_patch(patch, lines)[:2], (False, []))
        trusted = ("actions/*", "vendor/tool")
        self.assertEqual(is_workflow_version_bump_patch(patch, lines, trusted)[:2], (True, targets))
        result = classify(CI, patch, 2, 2, head="\n".join(lines))
        self.assertEqual(result["tier"], "RED")
        self.assertIn("workflow_untrusted_pin", result["categories"])

    def test_version_keys_inline_pins_and_mixed_sha(self):
        for before, after in (
            ("version: 1", "version: 2"),
            ("  - node-version: 'v1.2' # old", "  - node-version: 'v2.0' # new"),
            ('TOOL_VERSION: "1.2.3-rc.1"', 'TOOL_VERSION: "1.2.3"'),
            ("run: install tool==1.0 lib@2.1", "run: install tool==1.0 lib@2.2"),
            ("run: install a==1.0 b==2.0", "run: install a==2.0 b==3.0"),
        ):
            patch = replacement(before, after)
            with self.subTest(patch=patch):
                self.assertEqual(is_workflow_version_bump_patch(patch)[:2], (True, []))
                self.assertIs(parse_pure_workflow_sha_patch(patch, [after])[0], False)
                self.assertIs(is_workflow_version_bump_patch(patch + "\n+run: other")[0], False)
        patch = replacement(STEP + OLD, STEP + NEW, 4)
        patch += "\n" + replacement("          version: 1", "          version: 2", 6)
        lines = STEPS + [STEP + NEW, "        with:", "          version: 2"]
        self.assertIs(parse_pure_workflow_sha_patch(patch, lines)[0], False)
        self.assertEqual(is_workflow_version_bump_patch(patch, lines)[:2], (True, [("actions/checkout", NEW)]))
        result = classify(CI, patch, 2, 2, head="\n".join(lines))
        self.assertEqual(result["tier"], "YELLOW")
        self.assertIn("workflow_version_bump", result["categories"])

    def test_reject_version_lookalikes_and_privileged_lines(self):
        for before, after in (
            ("version: 1", "version: 1"),
            ("version: 1 # old", "version: 1 # new"),
            ("version: 1", "version: 2'"),
            ("version: 1", "other-version: 2"),
            ("version: 1", "run: echo ok"),
            ("run: echo ok", "version: 2"),
            ("run: install a==1.0", "run: install b==2.0"),
            ("run: install a==1.0", "run: install a==2.0 b==2.0"),
            ("run: install a==1.0", "run: install a==2.0 && other"),
            ("run: install a==1.0", "run: install a==2.0 # note"),
            ("version: 1 # secrets", "version: 2"),
            ("version: 1", "version: 2 # id-token"),
            ("version: 1", "version: 2 # workflow_run"),
            ("permissions: tool@1.0", "permissions: tool@2.0"),
            ("uses: vendor/tool@1.0", "uses: vendor/tool@2.0"),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(is_workflow_version_bump_patch(replacement(before, after))[:2], (False, []))


class PatchCompletenessTests(unittest.TestCase):
    def test_wrong_counts_and_missing_patch_fail_closed(self):
        for patch, adds, dels in (
            ("+ok", None, 0), ("-ok", 0, "1"), ("+ok", -1, 0), ("-ok", 0, -1),
            ("+ok", 2, 0), ("-ok", 0, 2), ("-old\n+new", 2, 1), ("-old\n+new", 1, 2),
            ("", 1, 0), (None, 0, 1), (None, 0, 0), (["+ok"], 1, 0),
        ):
            with self.subTest(patch=patch, adds=adds, dels=dels):
                result = classify("src/file.py", patch, adds, dels)
                self.assertEqual(result["tier"], "RED")
                self.assertIs(result["uncertain"], True)

    def test_truncated_workflow_cannot_use_pin_exception(self):
        patch = replacement(STEP + OLD, STEP + NEW, 4)
        for adds, dels in ((2, 1), (1, 2), (2, 2)):
            result = classify(CI, patch, adds, dels, head="\n".join(STEPS + [STEP + NEW]))
            self.assertEqual(result["tier"], "RED")
            self.assertIs(result["uncertain"], True)

    def test_zero_changes_rename_binary_or_empty_text(self):
        self.assertEqual(classify("file.py", None, 0, 0, status="renamed")["tier"], "GREEN")
        self.assertEqual(classify("file.py", "", 0, 0)["tier"], "GREEN")
        for ext in ("PNG", "jpg", "jpeg", "gif", "webp", "ico", "bmp",
                    "woff", "woff2", "ttf", "otf", "eot", "pdf"):
            for status in ("added", "modified", "removed"):
                with self.subTest(ext=ext, status=status):
                    self.assertEqual(classify("asset." + ext, None, 0, 0, status=status)["tier"], "GREEN")
        for path, status in (("file.zip", "added"), ("asset.png", "unknown"), ("asset.png", "")):
            self.assertIs(classify(path, None, 0, 0, status=status)["uncertain"], True)

    def test_file_headers_are_ignored_only_before_a_hunk(self):
        patch = "--- a/old\n+++ b/new\n@@ -1 +1 @@\n--- old\n+++ new"
        self.assertEqual(classify("file.py", patch, 1, 1)["tier"], "GREEN")
        for patch, adds, dels in (("+ok", 1, 0), ("-old", 0, 1),
                                  ("--- a/old\n+++ b/new\n@@ -1 +1 @@\n-old\n+new", 1, 1)):
            with self.subTest(patch=patch):
                self.assertEqual(classify("file.py", patch, adds, dels)["tier"], "GREEN")
        for patch in ("+++ skip review\n@@ -1 +1 @@\n-old\n+new",
                      "--- required\n@@ -1 +1 @@\n-old\n+new"):
            self.assertEqual(analyze_governance_doc_change(patch, "modified")[0], "docs")
        for patch in ("@@ -1 +1 @@\n-old\n+++ skip review", "@@ -1 +1 @@\n--- required\n+new"):
            self.assertEqual(analyze_governance_doc_change(patch, "modified")[0], "loosen")


class ProtectedPatternTests(unittest.TestCase):
    def check_red(self, path, patch, category):
        result = classify(path, patch)
        self.assertEqual(result["tier"], "RED")
        self.assertIn(category, result["categories"])

    def test_funds_path_segments_and_repository_layouts(self):
        for hit, miss in (
            ("src/interactive_brokers_platform/application/job.py", "src/app/application/job.py"),
            ("entrypoints/job.py", "entrypoint/job.py"),
            ("src/main.py", "src/domain.py"),
            ("src/quant_platform_kit/common/job.py", "src/kit/common/job.py"),
            ("src/risk/check.py", "src/risks/check.py"),
            ("runtimeControl.py", "runtimeControls.py"),
            ("trades.py", "trademark.py"),
            ("executionEngine.py", "executionEngines.py"),
            ("preSubmit.py", "preSubmitted.py"),
            ("pilot_reservation.py", "pilot_reservations.py"),
            ("wallets.py", "walletize.py"),
            ("withdrawals.py", "withdrawable.py"),
            ("sizing.py", "resizing.py"),
            ("risk_budget.py", "risk_budgets.py"),
            ("escrow.py", "escrows.py"),
        ):
            with self.subTest(hit=hit, miss=miss):
                self.assertIs(matches_unattended_funds_deny_list(hit), True)
                self.assertIs(matches_unattended_funds_deny_list(miss), False)

    def test_approval_deploy_and_access_paths(self):
        for category, hit, miss in (
            ("money_trading", "cfg/ownerApproval.json", "cfg/ownerApproved.json"),
            ("money_trading", "cfg/envelope.json", "cfg/envelopes.json"),
            ("money_trading", "FuseControl/goldens/data.md", "FuseControl/golden/data.md"),
            ("production_deploy", "infra/app.py", "infrared/app.py"),
            ("production_deploy", "helm/chart.yaml", "helmet/chart.yaml"),
            ("production_deploy", "cfg/wrangler.jsonc", "cfg/wrangler.json5"),
            ("production_deploy", "app/Dockerfile.dev", "app/Dockerfiles"),
            ("production_deploy", "vars/site.tfvars", "vars/site.tfvars.txt"),
            ("secrets_iam", "cfg/oauth.json", "cfg/oauth2.json"),
            ("secrets_iam", "cfg/kms.json", "cfg/kms2.json"),
            ("secrets_iam", "cfg/serviceAccount.json", "cfg/serviceAccountant.json"),
            ("secrets_iam", "cfg/.env.local", "cfg/.env.example"),
            ("secrets_iam", "cfg/file.pem", "cfg/file.pem.txt"),
        ):
            with self.subTest(hit=hit, miss=miss):
                self.check_red(hit, "+change", category)
                self.assertEqual(classify(miss, "+change")["tier"], "GREEN")

    def test_trading_controls_in_diff(self):
        for word in ("live_trading", "no_new_risk", "max_drawdown", "max_order_qty",
                     "capital_limit", "buying_power_limit", "exposure_limit",
                     "risk_budget", "spending_limit", "approved_by_owner"):
            with self.subTest(word=word):
                self.check_red("app.py", "+" + word, "money_trading")
                self.assertEqual(classify("app.py", "+" + word + "_note")["tier"], "GREEN")

    def test_sensitive_changes_and_safety_bypasses(self):
        for category, hit, miss in (
            ("secrets_iam", "secrets.EXTRA", "secrets.GITHUB_TOKEN"),
            ("secrets_iam", "id-token: write", "id-token: read"),
            ("secrets_iam", "aws_iam_role", "aws_role"),
            ("secrets_iam", '"Effect": "Allow"', '"Effect": "Deny"'),
            ("rule_loosening", "# nosec", "# nosection"),
            ("rule_loosening", "continue-on-error: true", "continue-on-error: false"),
            ("rule_loosening", "allow_failure: true", "allow_failure: false"),
        ):
            with self.subTest(hit=hit, miss=miss):
                self.check_red("src/job.py", "+" + hit, category)
                self.assertEqual(classify("src/job.py", "+" + miss)["tier"], "GREEN")

    def test_skip_directives_only_on_added_test_lines(self):
        for hit, miss in (("unittest.skipIf", "unittest.mock"), ("pytest.mark.xfail", "pytest.mark.slow"),
                          ("describe.skip", "describe.only"), ("t.Skip()", "t.Log()"), ("@Ignore", "@Ignored")):
            with self.subTest(hit=hit):
                self.check_red("src/job.spec.js", "+" + hit, "rule_loosening")
                self.assertEqual(classify("src/job.spec.js", "+" + miss)["tier"], "GREEN")
                self.assertEqual(classify("tests/job.js", "-" + hit, 0, 1)["tier"], "GREEN")
                self.assertEqual(classify("contest/job.js", "+" + hit)["tier"], "GREEN")

    def test_deploy_workflows_by_name_and_body(self):
        self.assertIs(is_deploy_workflow_path(".github/workflows/RELEASE.yaml"), True)
        self.assertIs(is_deploy_workflow_path(".github/workflows/RELEASE.yaml.bak"), False)
        for hit, miss in (
            ("environment: production", "environment: staging"),
            ("run: wrangler deploy", "run: wrangler dev"),
            ("run: kubectl apply", "run: kubectl diff"),
            ("run: HELM upgrade", "run: HELM lint"),
            ("run: az deployment", "run: az version"),
        ):
            with self.subTest(hit=hit):
                self.assertIs(is_deploy_workflow_content(hit), True)
                self.assertIs(is_deploy_workflow_content(miss), False)

    def test_privileged_workflow_features(self):
        for hit, miss in (
            ("env: secrets.EXTRA", "env: secrets.GITHUB_TOKEN"),
            ("environment: stage", "environments: stage"),
            ("runs-on: self-hosted", "runs-on: hosted"),
            ("id-token: read", "contents: read"),
            ("on: workflow_run", "on: push"),
            ('{"contents": write}', '{"contents": read}'),
            ("- uses: actions/checkout@v2", "- uses: actions/checkout@" + NEW),
        ):
            with self.subTest(hit=hit):
                self.assertTrue(privileged_workflow_reason("permissions: {}\n" + hit))
                self.assertFalse(privileged_workflow_reason("permissions: {}\n" + miss))

    def test_governance_paths_and_near_misses(self):
        for hit, miss in (
            ("AGENTS.md", "AGENT.md"),
            ("pr-governance/docs.txt", "pr-governance-old/docs.txt"),
            ("gates/check.py", "gate/check.py"),
            (".github/governance/config", "config/governance/config"),
            ("governance/autoland.json", "rules/autoland.json"),
            ("docs/policy-extra.json", "docs/policy-extra.txt"),
            ("CODEOWNERS", "CODEOWNER"),
            (".gitleaks.toml", ".gitleaks.yaml"),
            (".pre-commit-config.yaml", ".pre-commit-config.yml"),
        ):
            with self.subTest(hit=hit):
                self.assertIs(is_protected_path(hit), True)
                self.assertIs(is_protected_path(miss), False)
        for path in ("CODEOWNERS", ".github/CODEOWNERS", ".gitleaks.toml", ".pre-commit-config.yaml"):
            with self.subTest(path=path):
                result = classify(path, "+# note", head="# note", base_contents={path: ""})
                self.assertEqual(result["tier"], "YELLOW")
                self.assertIn("governance_tighten", result["categories"])
        self.check_red("gates/check.py", "+change", "governance_code")
        self.assertIn("governance_docs", classify("SECURITY.md", "+note")["categories"])

    def test_only_gate_sync_tests_are_allowlisted(self):
        for name, tier in (("test_merge_gate.py", "YELLOW"), ("test_merge_gate_more.py", "YELLOW"),
                           ("test_merge_gates.py", "RED"), ("test_merge_gate.py.bak", "RED")):
            with self.subTest(name=name):
                result = classify("governance/tests/" + name, "+change", allowlisted_gate_sync_ok=True)
                self.assertEqual(result["tier"], tier)

    def test_governance_doc_loosenings(self):
        for hit, miss in (
            ("-must not", "-mustard"),
            ("-owner-approved", "-owner-approval"),
            ("-fail-closed", "-fail-safe"),
            ("+bypass gate", "+bypass road"),
            ("+waive approval", "+request approval"),
            ("+免除审批", "+申请审批"),
        ):
            with self.subTest(hit=hit):
                self.assertEqual(analyze_governance_doc_change(hit, "modified")[0], "loosen")
                self.assertEqual(analyze_governance_doc_change(miss, "modified")[0], "docs")
