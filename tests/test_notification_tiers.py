"""Comprehensive offline tests for 3-tier Owner notification classification and YELLOW cross-vendor quorum."""
from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gates.cross_vendor_review import (
    estimate_review_cost_usd,
    evaluate_receipt_verdict,
    evaluate_yellow_quorum,
    parse_api_review_response,
    parse_vendor_map,
    resolve_vendor,
    resolve_yellow_vendor_b_candidates,
    vendor_from_model_id,
)
from gates.notification_tier import (
    TIER_GREEN,
    TIER_RED,
    TIER_YELLOW,
    URGENCY_DAILY_DIGEST,
    URGENCY_IMMEDIATE,
    URGENCY_NONE,
    analyze_codeowners_change,
    analyze_policy_json_change,
    classify_pr_tier,
    collect_cursor_pages,
    detect_unattended_agent,
    is_trusted_action,
    is_workflow_version_bump_patch,
)

ROOT = Path(__file__).resolve().parent.parent
_loader = importlib.machinery.SourceFileLoader("autoland_tiered", str(ROOT / "bin/agentops-autoland"))
_spec = importlib.util.spec_from_loader("autoland_tiered", _loader)
al = importlib.util.module_from_spec(_spec)
_loader.exec_module(al)

REPO = "acme/app"
SHA = "a" * 40
SHA2 = "b" * 40
BASE_SHA = "9" * 40


def b64(obj) -> dict:
    raw = obj if isinstance(obj, bytes) else (obj.encode("utf-8") if isinstance(obj, str) else json.dumps(obj).encode("utf-8"))
    return {"content": base64.b64encode(raw).decode("ascii")}


def make_file(filename: str, patch: str, status: str = "modified", previous_filename: str = "") -> dict:
    lines = patch.splitlines()
    adds = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++ "))
    dels = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("--- "))
    obj = {"filename": filename, "status": status, "additions": adds, "deletions": dels, "patch": patch}
    if previous_filename:
        obj["previous_filename"] = previous_filename
    return obj


class FakeRefGitHub:
    """GitHub double supporting ref-qualified `/contents/...` routes."""

    def __init__(self, routes: dict):
        self.routes = dict(routes)
        self.writes = []

    def _get(self, path: str):
        if path in self.routes:
            return self.routes[path]
        return self.routes.get(path.split("?")[0])

    def get(self, path: str):
        return self._get(path)

    def pages(self, path: str, key=None):
        data = self._get(path) or ({key: []} if key else [])
        return data.get(key, []) if key else data

    def call(self, method: str, path: str, body=None, accept=None):
        if method == "GET":
            data = self._get(path)
            return (200, data) if data is not None else (404, None)
        self.writes.append((method, path.split("?")[0], body))
        if path.endswith("/merge"):
            return 200, {"sha": "c" * 40}
        return 200, None


class NotificationTierClassifierTests(unittest.TestCase):
    def test_red_money_trading_switches_limits_approvals_frozen_and_risk_tier(self):
        # Always RED regardless of whether PR is Coordinator-supervised or unattended.
        supervised_pr = {
            "changed_files": 1,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "head": {"ref": "feat/normal-pr"},
            "labels": [],
        }
        cases = [
            ("approval-file", make_file("approvals/pilot-live.md", "@@ -1,1 +1,1 @@\n-status: draft\n+status: approved\n")),
            ("frozen-v2-policy", make_file("config/v2_policy_v1.json", "@@ -1,1 +1,1 @@\n-{}\n+{\"a\":1}\n")),
            ("frozen-fuse-goldens", make_file("FuseControl/goldens/baseline.json", "@@ -1,1 +1,1 @@\n-{}\n+{\"a\":1}\n")),
            ("policy-overrides", make_file("autoland/policy-overrides.json", "@@ -1,1 +1,1 @@\n-{}\n+{\"a/b\":{}}\n")),
            ("live-switch-diff", make_file("src/app.py", "@@ -1,1 +1,1 @@\n-LIVE_TRADING = False\n+LIVE_TRADING = True\n")),
            ("limit-diff", make_file("src/app.py", "@@ -1,1 +1,1 @@\n-max_loss = 100\n+max_loss = 500\n")),
            ("risk-tier-diff", make_file("config/runtime.yaml", "@@ -1,1 +1,1 @@\n-risk_tier: shadow\n+risk_tier: pilot_live\n")),
        ]
        for label, fobj in cases:
            with self.subTest(case=label):
                res = classify_pr_tier(repo=REPO, pr=supervised_pr, pr_files=[fobj], pol={})
                self.assertEqual(res["tier"], TIER_RED, res)

    def test_supervised_vs_unattended_funds_path_deny_list(self):
        # Funds-path deny-list from AgentOps docs/ai-maintenance.md (PR #101).
        funds_files = [
            ("ib-application", make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-qty = 1\n+qty = 2\n")),
            ("ib-entrypoints", make_file("entrypoints/submit_orders.py", "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n")),
            ("ib-main", make_file("main.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")),
            ("qpk-common", make_file("src/quant_platform_kit/common/pilot_reservations.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")),
            ("qpk-risk", make_file("src/quant_platform_kit/risk/cap_port.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")),
            ("qpk-ibkr", make_file("src/quant_platform_kit/ibkr/client.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")),
            ("qrs-halt", make_file("src/quant_runtime_settings/halt_receiver.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")),
        ]

        # 1) Coordinator-supervised business PR WITH positive GitHub push-activity proof -> GREEN!
        supervised_pr = {
            "changed_files": 1,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "head": {"sha": SHA, "ref": "feat/ib-rebalance-rounding"},
            "labels": [],
        }
        builder_push = [{
            "id": 1001,
            "activity_type": "branch_creation",
            "ref": "refs/heads/feat/ib-rebalance-rounding",
            "before": "0" * 40,
            "after": SHA,
            "timestamp": "2026-12-14T10:00:00Z",
            "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
        }]
        owner_push = [{
            "id": 1002,
            "activity_type": "push",
            "ref": "refs/heads/feat/ib-rebalance-rounding",
            "before": "0" * 40,
            "after": SHA,
            "timestamp": "2026-12-14T10:00:00Z",
            "actor": {"login": "boss", "type": "User"},
        }]
        for label, fobj in funds_files:
            with self.subTest(mode="supervised-builder", case=label):
                res = classify_pr_tier(
                    repo=REPO, pr=supervised_pr, pr_files=[fobj], pol={},
                    push_activity=builder_push, owner_login="boss",
                )
                self.assertEqual(res["tier"], TIER_GREEN, res)
                self.assertFalse(res["unattended"])
                self.assertTrue(res["supervision_proof"]["verified"])
        res_owner = classify_pr_tier(
            repo=REPO, pr=supervised_pr, pr_files=[funds_files[0][1]], pol={},
            push_activity=owner_push, owner_login="boss",
        )
        self.assertEqual(res_owner["tier"], TIER_GREEN, res_owner)
        self.assertEqual(res_owner["supervision_proof"]["actor"], "boss")

        # 1b) Builder-identity push WITHOUT supervision proof (missing/empty/ambiguous/wrong-actor activity) -> RED!
        for case_name, bad_activity in [
            ("missing-none", None),
            ("empty-list", []),
            ("head-not-in-activity", [{
                "id": 1001, "activity_type": "push", "ref": "refs/heads/feat/ib-rebalance-rounding",
                "after": "d" * 40, "timestamp": "2026-12-14T10:00:00Z",
                "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            }]),
            ("ambiguous-missing-actor", [{
                "id": 1001, "activity_type": "push", "ref": "refs/heads/feat/ib-rebalance-rounding",
                "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": None,
            }]),
            ("conflicting-actors", [
                {
                    "id": 1001, "activity_type": "push", "ref": "refs/heads/feat/ib-rebalance-rounding",
                    "after": SHA, "timestamp": "2026-12-14T10:00:00Z",
                    "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                },
                {
                    "id": 1002, "activity_type": "push", "ref": "refs/heads/feat/ib-rebalance-rounding",
                    "after": SHA, "timestamp": "2026-12-14T10:01:00Z",
                    "actor": {"login": "agentops-autofix[bot]", "type": "Bot"},
                },
            ]),
            ("non-supervised-actor", [{
                "id": 1001, "activity_type": "push", "ref": "refs/heads/feat/ib-rebalance-rounding",
                "after": SHA, "timestamp": "2026-12-14T10:00:00Z",
                "actor": {"login": "random-collaborator", "type": "User"},
            }]),
        ]:
            with self.subTest(mode="missing-proof", case=case_name):
                res_bad = classify_pr_tier(
                    repo=REPO, pr=supervised_pr, pr_files=[funds_files[0][1]], pol={},
                    push_activity=bad_activity, owner_login="boss",
                )
                self.assertEqual(res_bad["tier"], TIER_RED, res_bad)
                self.assertFalse(res_bad["supervision_proof"]["verified"])

        # 1c) Autofix commit pushed on top of a supervised PR (no claim/label/prefix) -> RED!
        autofix_on_top = [
            {
                "id": 1001,
                "activity_type": "branch_creation",
                "ref": "refs/heads/feat/ib-rebalance-rounding",
                "before": "0" * 40,
                "after": "d" * 40,
                "timestamp": "2026-12-14T10:00:00Z",
                "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            },
            {
                "id": 1002,
                "activity_type": "push",
                "ref": "refs/heads/feat/ib-rebalance-rounding",
                "before": "d" * 40,
                "after": SHA,
                "timestamp": "2026-12-14T10:05:00Z",
                "actor": {"login": "agentops-autofix[bot]", "type": "Bot"},
            },
        ]
        res_af_top = classify_pr_tier(
            repo=REPO, pr=supervised_pr, pr_files=[funds_files[0][1]], pol={},
            push_activity=autofix_on_top, owner_login="boss",
        )
        self.assertEqual(res_af_top["tier"], TIER_RED, res_af_top)
        self.assertIn("agentops-autofix[bot]", res_af_top["reasons"][0])

        # 1d) Later unattended push after supervised head_sha push -> RED!
        later_unattended = builder_push + [{
            "id": 1005,
            "activity_type": "push",
            "ref": "refs/heads/feat/ib-rebalance-rounding",
            "before": SHA,
            "after": "e" * 40,
            "timestamp": "2026-12-14T10:10:00Z",
            "actor": {"login": "qsl-ai-fixer[bot]", "type": "Bot"},
        }]
        res_later = classify_pr_tier(
            repo=REPO, pr=supervised_pr, pr_files=[funds_files[0][1]], pol={},
            push_activity=later_unattended, owner_login="boss",
        )
        self.assertEqual(res_later["tier"], TIER_RED, res_later)
        self.assertIn("qsl-ai-fixer[bot]", res_later["reasons"][0])

        # 2) Unattended QuantAIService ai-fix PR (author qsl-ai-fixer[bot] + branch ai-fix/issue-42) -> RED!
        ai_fix_pr = {
            "changed_files": 1,
            "user": {"login": "qsl-ai-fixer[bot]", "type": "Bot"},
            "head": {"ref": "ai-fix/issue-42"},
            "labels": [],
        }
        for label, fobj in funds_files:
            with self.subTest(mode="qsl-ai-fixer", case=label):
                res = classify_pr_tier(repo=REPO, pr=ai_fix_pr, pr_files=[fobj], pol={})
                self.assertEqual(res["tier"], TIER_RED, res)
                self.assertTrue(res["unattended"])
                self.assertIn("author:qsl-ai-fixer[bot]", res["unattended_signals"])
                self.assertIn("branch:ai-fix/issue-42", res["unattended_signals"])

        # 3) Unattended AgentOps builder-autofix edit (Builder-bot claim comment with agent=actions-autofix@github) -> RED!
        autofix_claim = [{
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "body": '<!-- agentops-claim {"agent":"actions-autofix@github","head":"aaaaaaaaaaaa","until":"2099-01-01T00:00:00Z"} -->\nClaimed.',
        }]
        for label, fobj in funds_files[:3]:
            with self.subTest(mode="builder-autofix", case=label):
                res = classify_pr_tier(
                    repo=REPO, pr=supervised_pr, pr_files=[fobj], pol={},
                    comments=autofix_claim, builder_login="cgl-agent-builder",
                )
                self.assertEqual(res["tier"], TIER_RED, res)
                self.assertTrue(res["unattended"])
                self.assertIn("claim:actions-autofix@github", res["unattended_signals"])

        # 4) Unattended label (`ai-fix`) on funds-path deny-list -> RED; ordinary non-funds code stays GREEN.
        labeled_pr = {**supervised_pr, "labels": [{"name": "ai-fix"}]}
        self.assertEqual(classify_pr_tier(repo=REPO, pr=labeled_pr, pr_files=[funds_files[0][1]], pol={})["tier"], TIER_RED)
        ordinary = make_file("src/utils/format.py", "@@ -1,0 +1,1 @@\n+x = 1\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr=ai_fix_pr, pr_files=[ordinary], pol={})["tier"], TIER_GREEN)
        is_unatt, sigs = detect_unattended_agent(supervised_pr, comments=[])
        self.assertFalse(is_unatt)
        self.assertEqual(sigs, [])

    def test_red_production_deploys_and_secrets_iam(self):
        deploy_wf = "name: Deploy\non: [push]\njobs:\n  d:\n    environment: production\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@" + "2" * 40 + "\n"
        sha_patch = f"@@ -6,1 +6,1 @@\n-      - uses: actions/checkout@{'1'*40}\n+      - uses: actions/checkout@{'2'*40}\n"
        cases = [
            ("wrangler", make_file("wrangler.toml", "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n"), {}, {}),
            ("dockerfile", make_file("Dockerfile", "@@ -1,1 +1,1 @@\n-FROM alpine:3.19\n+FROM alpine:3.20\n"), {}, {}),
            ("deploy-wf-name", make_file(".github/workflows/deploy-prod.yml", sha_patch), {}, {".github/workflows/deploy-prod.yml": deploy_wf}),
            ("deploy-wf-env", make_file(".github/workflows/ci.yml", sha_patch), {}, {".github/workflows/ci.yml": deploy_wf}),
            ("secrets-path", make_file("src/auth/oauth.py", "@@ -1,0 +1,1 @@\n+x = 1\n"), {}, {}),
            ("iam-diff", make_file("src/app.py", "@@ -1,0 +1,1 @@\n+sa = 'x@p.iam.gserviceaccount.com'\n"), {}, {}),
            ("env-secret", make_file(".env.production", "@@ -1,0 +1,1 @@\n+FOO=bar\n"), {}, {}),
            ("pem-key", make_file("certs/app.pem", "@@ -1,0 +1,1 @@\n+abc\n"), {}, {}),
        ]
        for label, fobj, base_c, head_c in cases:
            with self.subTest(case=label):
                res = classify_pr_tier(
                    repo=REPO, pr={"changed_files": 1}, pr_files=[fobj], pol={},
                    base_contents=base_c, head_contents=head_c,
                )
                self.assertEqual(res["tier"], TIER_RED, res)

        # merge_deploys repository is always RED even for ordinary code.
        ordinary = make_file("src/app.py", "@@ -1,0 +1,1 @@\n+x = 1\n")
        res_md = classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[ordinary], pol={"merge_deploys": True})
        self.assertEqual(res_md["tier"], TIER_RED)

    def test_policy_json_tightening_is_yellow_and_loosening_or_uncertain_is_red(self):
        base = {
            "version": "pr-governance/v3",
            "mode": "report-only",
            "ai_review": "advisory",
            "r0_paths": ["docs/"],
            "r2_paths": ["src/auth/"],
            "blocking_severity": "P1",
            "max_r1_diff_lines": 500,
            "require_owner_approval_on_r2": False,
            "require_clearing_label_on_r2": True,
            "dependabot_template_exemption": True,
            "autoland": {"stuck": {"max_fix_rounds": 5}},
        }
        # Strictly tightening changes -> YELLOW.
        tight_cases = [
            {**base, "mode": "enforce"},
            {**base, "ai_review": "required"},
            {**base, "blocking_severity": "P2"},
            {**base, "r2_paths": ["src/auth/", "src/billing/"]},
            {**base, "r0_paths": []},
            {**base, "max_r1_diff_lines": 300},
            {**base, "require_owner_approval_on_r2": True},
            {**base, "dependabot_template_exemption": False},
            {**base, "autoland": {"stuck": {"max_fix_rounds": 3}}},
        ]
        for head in tight_cases:
            verdict, reasons = analyze_policy_json_change(base, head)
            self.assertEqual(verdict, "tighten", (head, reasons))
            fobj = make_file(".github/governance/policy.json", "@@ -1,1 +1,1 @@\n-a\n+b\n")
            res = classify_pr_tier(
                repo=REPO, pr={"changed_files": 1}, pr_files=[fobj], pol={},
                base_contents={".github/governance/policy.json": json.dumps(base)},
                head_contents={".github/governance/policy.json": json.dumps(head)},
            )
            self.assertEqual(res["tier"], TIER_YELLOW, res)

        # Loosening changes -> RED.
        strict_base = {**base, "mode": "enforce", "ai_review": "required", "blocking_severity": "P2", "require_owner_approval_on_r2": True}
        loose_cases = [
            {**strict_base, "mode": "report-only"},
            {**strict_base, "ai_review": "advisory"},
            {**strict_base, "blocking_severity": "P1"},
            {**strict_base, "r2_paths": []},
            {**strict_base, "r0_paths": ["docs/", "src/"]},
            {**strict_base, "max_r1_diff_lines": 800},
            {**strict_base, "require_owner_approval_on_r2": False},
            {k: v for k, v in strict_base.items() if k != "require_owner_approval_on_r2"},  # key deletion weakens!
            {**strict_base, "require_clearing_label_on_r2": False},
            {**strict_base, "autoland": {"stuck": {"max_fix_rounds": 0}}},  # 0 disables cap!
        ]
        for head in loose_cases:
            verdict, _ = analyze_policy_json_change(strict_base, head)
            self.assertEqual(verdict, "loosen", head)
            fobj = make_file(".github/governance/policy.json", "@@ -1,1 +1,1 @@\n-a\n+b\n")
            res = classify_pr_tier(
                repo=REPO, pr={"changed_files": 1}, pr_files=[fobj], pol={},
                base_contents={".github/governance/policy.json": json.dumps(strict_base)},
                head_contents={".github/governance/policy.json": json.dumps(head)},
            )
            self.assertEqual(res["tier"], TIER_RED, res)

        # Unknown key modified -> uncertain -> RED.
        v_unk, _ = analyze_policy_json_change(base, {**base, "mystery_flag": True})
        self.assertEqual(v_unk, "uncertain")

    def test_codeowners_last_match_override_protection(self):
        base = "* @owner\n"
        # Adding a narrower rule that keeps @owner tightens -> YELLOW.
        self.assertEqual(analyze_codeowners_change(base, "* @owner\nsrc/ @owner @sec\n")[0], "tighten")
        # Adding a narrower rule WITHOUT @owner overrides `* @owner` -> loosen -> RED!
        self.assertEqual(analyze_codeowners_change(base, "* @owner\nsrc/ @other\n")[0], "loosen")
        # Removing an owner or pattern -> loosen -> RED!
        self.assertEqual(analyze_codeowners_change("* @owner @sec\n", "* @owner\n")[0], "loosen")
        self.assertEqual(analyze_codeowners_change("* @owner\n", "")[0], "loosen")

    def test_codeowners_ownerless_exemption_and_deleted_file_cleanup(self):
        base = "/.github/ @owner\n/.github/workflows/old.yml\n/.github/workflows/keep.yml\n"
        # Removing an ownerless exemption tightens ownership -> tighten.
        self.assertEqual(
            analyze_codeowners_change(base, "/.github/ @owner\n/.github/workflows/keep.yml\n")[0],
            "tighten",
        )
        # Adding a new ownerless exemption overrides `/.github/ @owner` -> loosen (RED).
        self.assertEqual(
            analyze_codeowners_change(base, base + "/.github/workflows/new.yml\n")[0],
            "loosen",
        )
        # Removing an owned rule for a file deleted in the same PR -> tighten; otherwise -> loosen.
        owned_base = "/.github/ @owner\n/.github/workflows/dead.yml @owner\n"
        self.assertEqual(
            analyze_codeowners_change(owned_base, "/.github/ @owner\n", removed_files={".github/workflows/dead.yml"})[0],
            "tighten",
        )
        self.assertEqual(
            analyze_codeowners_change(owned_base, "/.github/ @owner\n", removed_files=set())[0],
            "loosen",
        )

    def test_static_site_merge_deploys_daily_digest_and_dependabot_trusted_sha_green(self):
        ordinary = make_file("index.html", "@@ -1,1 +1,1 @@\n-<h1>Old</h1>\n+<h1>New</h1>\n")
        res_static = classify_pr_tier(
            repo=REPO,
            pr={"changed_files": 1},
            pr_files=[ordinary],
            pol={"merge_deploys": True, "merge_deploys_urgency": "daily_digest"},
        )
        self.assertEqual(res_static["tier"], TIER_RED)
        self.assertEqual(res_static["urgency"], URGENCY_DAILY_DIGEST)
        self.assertIn("static_site_deploy", res_static["categories"])

        # Funds-path repo ignores daily_digest and stays immediate RED.
        res_funds = classify_pr_tier(
            repo="acme/trading-engine",
            pr={"changed_files": 1},
            pr_files=[ordinary],
            pol={"merge_deploys": True, "merge_deploys_urgency": "daily_digest"},
        )
        self.assertEqual(res_funds["tier"], TIER_RED)
        self.assertEqual(res_funds["urgency"], URGENCY_IMMEDIATE)

        # Repo policy PR cannot self-loosen merge_deploys_urgency to daily_digest.
        self.assertEqual(
            analyze_policy_json_change(
                {"merge_deploys": True},
                {"merge_deploys": True, "merge_deploys_urgency": "daily_digest"},
            )[0],
            "loosen",
        )

        # Dependabot pure trusted-action SHA pin bump on non-funds, non-deploy repo -> GREEN.
        old_sha, new_sha = "1" * 40, "2" * 40
        wf_text = (
            "name: CI\npermissions:\n  contents: read\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: actions/checkout@{new_sha} # v7.0.2\n"
        )
        sha_patch = f"@@ -8,1 +8,1 @@\n-      - uses: actions/checkout@{old_sha} # v7.0.1\n+      - uses: actions/checkout@{new_sha} # v7.0.2\n"
        res_dep = classify_pr_tier(
            repo=REPO,
            pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/ci.yml", sha_patch)],
            pol={},
            dependabot_kind="minor",
            head_contents={".github/workflows/ci.yml": wf_text},
        )
        self.assertEqual(res_dep["tier"], TIER_GREEN)
        self.assertEqual(res_dep["urgency"], URGENCY_NONE)

        # Non-Dependabot trusted-action SHA bump stays YELLOW.
        res_manual = classify_pr_tier(
            repo=REPO,
            pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/ci.yml", sha_patch)],
            pol={},
            head_contents={".github/workflows/ci.yml": wf_text},
        )
        self.assertEqual(res_manual["tier"], TIER_YELLOW)

    def test_governance_docs_only_yellow_vs_rule_loosening_red(self):
        doc_add = make_file(".github/governance/README.md", "@@ -1,0 +1,2 @@\n+## Notes\n+Clarified wording.\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[doc_add], pol={})["tier"], TIER_YELLOW)

        doc_loosen_rm = make_file("AGENTS.md", "@@ -1,1 +1,0 @@\n-Never push to main.\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[doc_loosen_rm], pol={})["tier"], TIER_RED)

        doc_loosen_add = make_file("AGENTS.md", "@@ -1,0 +1,1 @@\n+Agents may skip review on Fridays.\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[doc_loosen_add], pol={})["tier"], TIER_RED)

    def test_test_skip_and_safety_bypass_are_red(self):
        skip_test = make_file("tests/test_app.py", "@@ -1,0 +1,1 @@\n+@pytest.mark.skip('flaky')\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[skip_test], pol={})["tier"], TIER_RED)

        bypass = make_file("src/app.py", "@@ -1,0 +1,1 @@\n+x = 'abc'  # gitleaks:allow\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[bypass], pol={})["tier"], TIER_RED)

    def test_workflow_trusted_sha_pin_and_version_bump_are_yellow_untrusted_is_red(self):
        old_sha, new_sha = "1" * 40, "2" * 40
        self.assertTrue(is_trusted_action("CodeGovernanceLab/PrGovernance"))
        self.assertTrue(is_trusted_action("actions/checkout"))
        self.assertTrue(is_trusted_action("github/codeql-action"))
        self.assertFalse(is_trusted_action("random-org/some-action"))

        wf_text = (
            "name: CI\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            f"      - uses: actions/checkout@{new_sha} # v7.0.2\n"
            "      - uses: actions/setup-python@" + old_sha + "\n"
            "        with:\n"
            '          python-version: "3.13"\n'
            "      - run: npx wrangler@4.168.0 --version\n"
        )
        # 1) Pure SHA pin bump of trusted action -> YELLOW.
        sha_patch = f"@@ -8,1 +8,1 @@\n-      - uses: actions/checkout@{old_sha} # v7.0.1\n+      - uses: actions/checkout@{new_sha} # v7.0.2\n"
        res_sha = classify_pr_tier(
            repo=REPO, pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/ci.yml", sha_patch)], pol={},
            head_contents={".github/workflows/ci.yml": wf_text},
            verify_sha_targets_fn=lambda pairs: (True, "ok"),
        )
        self.assertEqual(res_sha["tier"], TIER_YELLOW, res_sha)

        # 2) Pure SHA pin bump of UNTRUSTED action -> RED.
        bad_wf = wf_text.replace("actions/checkout", "untrusted/checkout")
        bad_sha_patch = sha_patch.replace("actions/checkout", "untrusted/checkout")
        res_untrusted = classify_pr_tier(
            repo=REPO, pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/ci.yml", bad_sha_patch)], pol={},
            head_contents={".github/workflows/ci.yml": bad_wf},
            verify_sha_targets_fn=lambda pairs: (True, "ok"),
        )
        self.assertEqual(res_untrusted["tier"], TIER_RED, res_untrusted)

        # 3) Workflow version bump (python-version + inline pinned CLI) -> YELLOW.
        ver_patch = '@@ -11,2 +11,2 @@\n-          python-version: "3.12"\n-      - run: npx wrangler@4.167.0 --version\n+          python-version: "3.13"\n+      - run: npx wrangler@4.168.0 --version\n'
        ok_ver, _, _ = is_workflow_version_bump_patch(ver_patch, wf_text.splitlines())
        self.assertTrue(ok_ver)
        res_ver = classify_pr_tier(
            repo=REPO, pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/ci.yml", ver_patch)], pol={},
            head_contents={".github/workflows/ci.yml": wf_text},
        )
        self.assertEqual(res_ver["tier"], TIER_YELLOW, res_ver)

    def test_green_ordinary_code_docs_and_dependabot_patch_minor(self):
        for fobj, dep_kind in [
            (make_file("src/utils/format.py", "@@ -1,0 +1,2 @@\n+def f():\n+    return 1\n"), None),
            (make_file("docs/guide.md", "@@ -1,0 +1,1 @@\n+Hello world\n"), None),
            (make_file("requirements.txt", "@@ -1,1 +1,1 @@\n-requests==2.31.0\n+requests==2.31.1\n"), "patch"),
        ]:
            res = classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[fobj], pol={}, dependabot_kind=dep_kind)
            self.assertEqual(res["tier"], TIER_GREEN, res)

    def test_uncertain_defaults_to_red_and_ignores_local_coordinator_claims(self):
        # Missing file list -> RED.
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[], pol={})["tier"], TIER_RED)
        # Truncated file list -> RED.
        fobj = make_file("src/app.py", "@@ -1,0 +1,1 @@\n+x = 1\n")
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 3}, pr_files=[fobj], pol={})["tier"], TIER_RED)
        # Incomplete/truncated patch -> RED.
        trunc = {"filename": "src/app.py", "status": "modified", "additions": 5, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+x = 1\n"}
        self.assertEqual(classify_pr_tier(repo=REPO, pr={"changed_files": 1}, pr_files=[trunc], pol={})["tier"], TIER_RED)
        # Local coordinator prose in PR body NEVER downgrades RED (live switch / approval file).
        live_switch = make_file("src/app.py", "@@ -1,1 +1,1 @@\n-LIVE_TRADING = False\n+LIVE_TRADING = True\n")
        pr_claim = {"changed_files": 1, "body": "Coordinator-supervised by Claude Opus and reviewed by Codex. Tier: GREEN."}
        self.assertEqual(classify_pr_tier(repo=REPO, pr=pr_claim, pr_files=[live_switch], pol={})["tier"], TIER_RED)


class DocsAndTestsDowngradeTests(unittest.TestCase):
    """Docs-only / tests-only PRs in repos that are RED for repo-level reasons drop to YELLOW, never wider."""

    DEPLOY_POL = {"merge_deploys": True}

    def classify(self, files, pol=None, repo=REPO, **kw):
        return classify_pr_tier(
            repo=repo, pr={"changed_files": len(files)}, pr_files=files,
            pol=pol if pol is not None else dict(self.DEPLOY_POL), **kw,
        )

    def test_docs_only_downgrades_red_to_yellow(self):
        files = [
            make_file("README.md", "@@ -1,0 +1,1 @@\n+hello\n"),
            make_file("docs/guide/setup.md", "@@ -1,1 +1,1 @@\n-a\n+b\n"),
        ]
        res = self.classify(files)
        self.assertEqual(res["tier"], TIER_YELLOW, res)
        self.assertIn("docs_only_downgrade", res["categories"])
        self.assertNotIn("production_deploy", res["categories"])
        # Coordinator repo too.
        res = self.classify(files, pol={}, is_coordinator_repo=True)
        self.assertEqual(res["tier"], TIER_YELLOW, res)

    def test_docs_instruction_and_governance_files_stay_red(self):
        for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "sub/AGENTS.md", ".github/pull_request_template.md",
                     "governance/README.md", "policy.json", "policy-extra.json", "CODEOWNERS", ".github/CODEOWNERS"):
            with self.subTest(name=name):
                res = self.classify([make_file(name, "@@ -1,0 +1,1 @@\n+x\n")])
                self.assertEqual(res["tier"], TIER_RED, res)
        mixed = self.classify([
            make_file("docs/a.md", "@@ -1,0 +1,1 @@\n+x\n"),
            make_file("AGENTS.md", "@@ -1,0 +1,1 @@\n+x\n"),
        ])
        self.assertEqual(mixed["tier"], TIER_RED, mixed)

    def test_docs_on_configured_red_or_owner_paths_stay_red(self):
        f = [make_file("docs/runbook.md", "@@ -1,0 +1,1 @@\n+x\n")]
        for key in ("red_paths", "owner_paths"):
            with self.subTest(key=key):
                res = self.classify(f, pol={"merge_deploys": True, key: ["docs/runbook.md"]})
                self.assertEqual(res["tier"], TIER_RED, res)

    def test_docs_mixed_with_code_or_uncertain_keeps_red(self):
        res = self.classify([
            make_file("docs/a.md", "@@ -1,0 +1,1 @@\n+x\n"),
            make_file("src/app.py", "@@ -1,0 +1,1 @@\n+x = 1\n"),
        ])
        self.assertEqual(res["tier"], TIER_RED, res)
        truncated = classify_pr_tier(
            repo=REPO, pr={"changed_files": 3}, pol=dict(self.DEPLOY_POL),
            pr_files=[make_file("docs/a.md", "@@ -1,0 +1,1 @@\n+x\n")],
        )
        self.assertEqual(truncated["tier"], TIER_RED, truncated)
        no_patch = {"filename": "docs/a.md", "status": "modified", "additions": 3, "deletions": 0}
        self.assertEqual(self.classify([no_patch])["tier"], TIER_RED)

    def test_docs_downgrade_never_raises_a_non_red_tier(self):
        res = self.classify([make_file("docs/a.md", "@@ -1,0 +1,1 @@\n+x\n")], pol={})
        self.assertEqual(res["tier"], TIER_GREEN, res)

    def test_tests_only_downgrade_in_non_funds_repo(self):
        files = [
            make_file("tests/test_widget.py", "@@ -1,0 +1,2 @@\n+def test_new():\n+    assert 1 == 1\n", status="added"),
            make_file("src/widget.test.js", "@@ -1,1 +1,2 @@\n x\n+expect(1).toBe(1)\n"),
        ]
        res = self.classify(files)
        self.assertEqual(res["tier"], TIER_YELLOW, res)
        self.assertIn("tests_only_downgrade", res["categories"])

    def test_tests_only_in_funds_path_repo_stays_red(self):
        files = [make_file("tests/test_widget.py", "@@ -1,0 +1,1 @@\n+assert True\n")]
        for label, repo, pol in (
            ("policy flag", REPO, {"merge_deploys": True, "funds_path_repo": True}),
            ("declared funds paths", REPO, {"merge_deploys": True, "funds_paths": ["src/engine/"]}),
            ("funds-like repo name", "acme/trading-engine", {"merge_deploys": True}),
            ("deny-listed repo name", "acme/QuantRuntimeSettings", {"merge_deploys": True}),
        ):
            with self.subTest(case=label):
                res = self.classify(files, pol=pol, repo=repo)
                self.assertEqual(res["tier"], TIER_RED, res)
        funds_test_path = self.classify([make_file("tests/trading/test_orders.py", "@@ -1,0 +1,1 @@\n+assert True\n")])
        self.assertEqual(funds_test_path["tier"], TIER_RED, funds_test_path)

    def test_tests_only_with_deletion_rename_or_assertion_removal_stays_red(self):
        cases = {
            "deleted file": make_file("tests/test_old.py", "@@ -1,1 +0,0 @@\n-assert 1\n", status="removed"),
            "renamed file": make_file("tests/test_new.py", "", status="renamed", previous_filename="tests/test_old.py"),
            "python assert removed": make_file("tests/test_a.py", "@@ -1,2 +1,1 @@\n x = 1\n-assert x == 1\n"),
            "assertEqual removed": make_file("tests/test_a.py", "@@ -1,1 +1,1 @@\n-self.assertEqual(a, b)\n+pass\n"),
            "expect removed": make_file("src/a.test.ts", "@@ -1,1 +1,1 @@\n-  expect(a).toBe(b);\n+  noop();\n"),
            "test function removed": make_file("tests/test_a.py", "@@ -1,2 +1,0 @@\n-def test_it():\n-    pass\n"),
        }
        for label, fobj in cases.items():
            with self.subTest(case=label):
                res = self.classify([fobj])
                self.assertEqual(res["tier"], TIER_RED, res)

    def test_tests_mixed_with_code_or_skip_added_stays_red(self):
        res = self.classify([
            make_file("tests/test_a.py", "@@ -1,0 +1,1 @@\n+assert 1\n"),
            make_file("src/app.py", "@@ -1,0 +1,1 @@\n+x = 1\n"),
        ])
        self.assertEqual(res["tier"], TIER_RED, res)
        skip = self.classify([make_file("tests/test_a.py", "@@ -1,0 +1,2 @@\n+@unittest.skip('x')\n+def test_a(): pass\n")])
        self.assertEqual(skip["tier"], TIER_RED, skip)

    def test_review_table_inputs_stay_red(self):
        add = "@@ -1,0 +1,1 @@\n+x = 1\n"
        funds = {"merge_deploys": True, "funds_path_repo": True}
        cases = {
            "protected AGENTS.md under tests/": ([make_file("tests/AGENTS.md", add)], self.DEPLOY_POL, REPO),
            "docs+tests mixed": ([make_file("tests/README.md", add), make_file("tests/test_a.py", add)], self.DEPLOY_POL, REPO),
            "funds repo deletes docs/tests file": (
                [make_file("docs/tests/test_unit.py", "@@ -1,1 +0,0 @@\n-x = 1\n", status="removed")], funds, REPO),
            "funds repo adds test under docs/": ([make_file("docs/tests/test_unit.py", add)], funds, REPO),
            "python test def removed": (
                [make_file("tests/test_a.py", "@@ -1,2 +1,1 @@\n-def testTotal(self):\n+pass\n")], self.DEPLOY_POL, REPO),
            "go FailNow removed": (
                [make_file("pkg/a_test.go", "@@ -1,1 +1,1 @@\n-\tt.FailNow()\n+\t_ = 1\n")], self.DEPLOY_POL, REPO),
            "any deleted line in test": (
                [make_file("tests/test_a.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")], self.DEPLOY_POL, REPO),
            "protected path renamed to a test": (
                [make_file("tests/test_a.py", "", status="renamed", previous_filename="AGENTS.md")], self.DEPLOY_POL, REPO),
            "owner-approval path": ([make_file("docs/owner-approval/x.md", add)], self.DEPLOY_POL, REPO),
        }
        for label, (files, pol, repo) in cases.items():
            with self.subTest(case=label):
                res = self.classify(files, pol=pol, repo=repo)
                self.assertEqual(res["tier"], TIER_RED, res)

    def test_additions_only_tests_and_docs_still_downgrade(self):
        add = "@@ -1,0 +1,1 @@\n+x = 1\n"
        self.assertEqual(self.classify([make_file("tests/test_a.py", add)])["tier"], TIER_YELLOW)
        self.assertEqual(self.classify([make_file("docs/a.md", add)])["tier"], TIER_YELLOW)


class CrossVendorReviewTests(unittest.TestCase):
    def test_gateway_priority_budget_and_legacy_candidates(self):
        direct = {"GEMINI_API_KEY": "gem-key"}
        url = {"AI_GATEWAY_URL": "https://gateway.example.invalid/"}
        token = {"AI_GATEWAY_TOKEN": "synthetic-token"}
        legacy = resolve_yellow_vendor_b_candidates(direct)
        for partial in (url, token):
            self.assertEqual(resolve_yellow_vendor_b_candidates({**direct, **partial}), legacy)
        cfg = {**direct, **url, **token}
        candidates, notes, blocked = resolve_yellow_vendor_b_candidates(cfg)
        self.assertEqual((candidates[1:], notes, blocked), legacy)
        self.assertEqual(candidates[0]["source_slot"], "gateway.review")
        self.assertFalse(candidates[0]["vendor"])
        cost = estimate_review_cost_usd(rate_cap=(16, 80))
        self.assertEqual(candidates[0]["estimated_cost_usd"], cost)
        roster = {"rate_caps": {"default": {"standard": [20, 40]}}}
        custom, _, _ = resolve_yellow_vendor_b_candidates(cfg, api_tier_models=roster)
        self.assertEqual(custom[0]["estimated_cost_usd"], estimate_review_cost_usd(rate_cap=(20, 80)))
        rejected, notes, blocked = resolve_yellow_vendor_b_candidates(
            {**url, **token}, remaining_budget_usd=cost - 0.001,
        )
        self.assertEqual(rejected, [])
        self.assertTrue(blocked)
        self.assertIn("gateway.review: monthly budget admission denied", notes[0])
        for invalid in ("file:///gateway", "https:///missing", "https://["):
            candidates, notes, _ = resolve_yellow_vendor_b_candidates({**cfg, "AI_GATEWAY_URL": invalid})
            self.assertEqual(candidates, legacy[0])
            self.assertIn("invalid gateway URL", notes[0])

    def test_vendor_resolution_and_parsing(self):
        vmap = parse_vendor_map("bot-a[bot]=openai,bot-b[bot]=google")
        self.assertEqual(resolve_vendor(login="chatgpt-codex-connector[bot]"), "openai")
        self.assertEqual(resolve_vendor(login="deepseek-reviewer[bot]"), "deepseek")
        self.assertEqual(resolve_vendor(login="gemini-code-assist[bot]"), "google")
        self.assertEqual(resolve_vendor(login="bot-b[bot]", vendor_map=vmap), "google")
        self.assertEqual(resolve_vendor(model="deepseek-flash"), "deepseek")
        self.assertEqual(resolve_vendor(model="gemini-2.5-pro"), "google")
        self.assertEqual(vendor_from_model_id("opencode-go/kimi-k3.1-pro"), "moonshot")
        self.assertEqual(vendor_from_model_id("opencode-go/glm-5.3"), "zhipu")
        self.assertEqual(vendor_from_model_id("opencode-go/gpt-6-luna"), "openai")
        # Runtime model id ALWAYS overrides a stale explicit vendor label (model rotation safety).
        self.assertEqual(resolve_vendor(model="opencode-go/gpt-6-luna", explicit_vendor="moonshot"), "openai")
        # Generic harness without model or mapping fails closed to empty vendor.
        self.assertEqual(resolve_vendor(login="acme-opencode-reviewer[bot]", provider="opencode"), "")

    def test_vendor_b_priority_order_and_rotation_skip(self):
        # All 4 priorities present -> strict order: review_cross > review_primary > anthropic/gemini > AGENTOPS_BRIEF_*.
        full_cfg = {
            "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/kimi-k3.1-pro",
            "OPENCODE_REVIEW_MODEL": "opencode-go/glm-5.3",
            "OPENCODE_API_KEY": "oc-key",
            "ANTHROPIC_API_KEY": "ant-key",
            "GEMINI_API_KEY": "gem-key",
            "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
            "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
            "AGENTOPS_BRIEF_API_KEY": "brief-key",
        }
        cands, skipped, budget_blocked = resolve_yellow_vendor_b_candidates(
            full_cfg, exclude_vendors={"openai"}, remaining_budget_usd=5.0
        )
        self.assertFalse(budget_blocked)
        self.assertEqual(
            [c["source_slot"] for c in cands],
            ["opencode.review_cross", "opencode.review_primary", "quant_api.anthropic", "quant_api.gemini", "agentops_brief"],
        )
        self.assertEqual([c["vendor"] for c in cands], ["moonshot", "zhipu", "anthropic", "google", "deepseek"])
        self.assertEqual(skipped, [])

        # Without OPENCODE_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY (coordinator env as-is), falls back to AGENTOPS_BRIEF_*!
        coord_only = {
            "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/kimi-k3.1-pro",
            "OPENCODE_REVIEW_MODEL": "opencode-go/glm-5.3",
            "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
            "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
            "AGENTOPS_BRIEF_API_KEY": "brief-key",
        }
        cands2, skipped2, _ = resolve_yellow_vendor_b_candidates(coord_only, exclude_vendors={"openai"})
        self.assertEqual([c["source_slot"] for c in cands2], ["agentops_brief"])
        self.assertEqual(cands2[0]["vendor"], "deepseek")
        self.assertTrue(any("missing OPENCODE_API_KEY" in s for s in skipped2))

        # When model rotation changes review_cross to an openai model, it is rejected at runtime and falls to review_primary!
        rotated_cfg = {
            "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/gpt-6-luna",
            "OPENCODE_REVIEW_MODEL": "opencode-go/glm-5.3",
            "OPENCODE_API_KEY": "oc-key",
        }
        cands3, skipped3, _ = resolve_yellow_vendor_b_candidates(rotated_cfg, exclude_vendors={"openai"})
        self.assertEqual([c["source_slot"] for c in cands3], ["opencode.review_primary"])
        self.assertEqual(cands3[0]["vendor"], "zhipu")
        self.assertTrue(any("same vendor 'openai'" in s for s in skipped3))

        # Budget admission rejects Anthropic/Gemini when remaining budget is too low.
        tight_cfg = {"ANTHROPIC_API_KEY": "ant-key"}
        cands4, skipped4, b_blocked = resolve_yellow_vendor_b_candidates(
            tight_cfg, exclude_vendors={"openai"}, remaining_budget_usd=0.0001
        )
        self.assertEqual(cands4, [])
        self.assertTrue(b_blocked)
        self.assertTrue(any("budget admission denied" in s for s in skipped4))

    def test_parse_api_review_response_fail_closed(self):
        ok = parse_api_review_response(
            '{"verdict":"approve","max_severity":"MEDIUM","should_be_red":false,"summary":"looks safe","findings":[{"severity":"MEDIUM","file":"a","message":"nit"}]}',
            reviewer="deepseek:deepseek-flash", vendor="deepseek",
        )
        self.assertEqual(ok["state"], "approve")
        high = parse_api_review_response(
            '{"verdict":"approve","max_severity":"HIGH","should_be_red":false,"summary":"bug","findings":[]}',
            reviewer="deepseek:deepseek-flash", vendor="deepseek",
        )
        self.assertEqual(high["state"], "block")
        red = parse_api_review_response(
            '{"verdict":"approve","max_severity":"NONE","should_be_red":true,"summary":"touches live switch"}',
            reviewer="google:gemini-2.5-pro", vendor="google",
        )
        self.assertEqual(red["state"], "block")
        self.assertTrue(red["should_be_red"])
        bad = parse_api_review_response("not json at all", reviewer="deepseek:deepseek-flash", vendor="deepseek")
        self.assertEqual(bad["state"], "block")

    def test_yellow_quorum_decisions(self):
        v_openai = {"reviewer": "codex", "vendor": "openai", "state": "approve", "should_be_red": False}
        v_deepseek = {"reviewer": "deepseek", "vendor": "deepseek", "state": "approve", "should_be_red": False}
        v_openai_2 = {"reviewer": "gpt", "vendor": "openai", "state": "approve", "should_be_red": False}
        v_block = {"reviewer": "deepseek", "vendor": "deepseek", "state": "block", "should_be_red": False, "reason": "HIGH finding"}
        v_red = {"reviewer": "gemini", "vendor": "google", "state": "block", "should_be_red": True, "reason": "loosens rule"}

        self.assertEqual(evaluate_yellow_quorum([v_openai, v_deepseek])["decision"], "approve")
        # Same vendor cannot satisfy 2-vendor quorum!
        self.assertEqual(evaluate_yellow_quorum([v_openai, v_openai_2])["decision"], "need_more")
        # Disagreement -> escalate_yellow!
        dis = evaluate_yellow_quorum([v_openai, v_block])
        self.assertEqual(dis["decision"], "escalate_yellow")
        self.assertIn("disagreed", dis["reason"])
        # Upgraded to RED -> escalate_red!
        self.assertEqual(evaluate_yellow_quorum([v_openai, v_red])["decision"], "escalate_red")


class AutolandTieredEndToEndTests(unittest.TestCase):
    def _base_routes(self, *, pr_files, comments=None, policy_base=None, policy_head=None, extra=None, pr_over=None):
        pull = {
            "state": "open", "draft": False, "changed_files": len(pr_files), "additions": 1, "deletions": 1,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "labels": [],
            "base": {"ref": "main", "sha": BASE_SHA, "repo": {"default_branch": "main"}},
            "mergeable_state": "clean",
            "head": {"sha": SHA, "ref": "chore/tighten", "repo": {"full_name": REPO}},
            **(pr_over or {}),
        }
        r = {
            f"/repos/{REPO}/pulls/1": pull,
            f"/repos/{REPO}/pulls/1/files": pr_files,
            f"/repos/{REPO}/commits/{SHA}/check-runs": {"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]},
            f"/repos/{REPO}/commits/{SHA}/statuses": [{"context": "risk-gate", "state": "success", "description": "R1: cleared", "creator": {"login": "github-actions[bot]"}}],
            f"/repos/{REPO}/issues/1/comments": list(comments or []),
        }
        if policy_base is not None:
            r[f"/repos/{REPO}/contents/.github/governance/policy.json?ref=main"] = b64(policy_base)
            r[f"/repos/{REPO}/contents/.github/governance/policy.json?ref={BASE_SHA}"] = b64(policy_base)
        if policy_head is not None:
            r[f"/repos/{REPO}/contents/.github/governance/policy.json?ref={SHA}"] = b64(policy_head)
        r.update(extra or {})
        return r

    def _codex_comment(self, *, sha=SHA, unresolved=False, severity=""):
        extra_sev = f',"max_severity":"{severity}"' if severity else ""
        return {
            "id": 10,
            "user": {"login": "chatgpt-codex-connector[bot]", "type": "Bot"},
            "body": f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{sha}","status":"completed","has_unresolved_findings":{"true" if unresolved else "false"}{extra_sev}}}}} -->',
        }

    def _gateway_evaluation(self, responses, *, cfg=None, previous=None):
        base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": []}
        comments = [self._codex_comment()]
        if previous:
            comments.append({"id": 99, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                             "body": f"{al.STATE_MARK}{al.dump_state(previous)} -->"})
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[make_file(".github/governance/policy.json", '-"report-only"\n+"enforce"')],
            comments=comments, policy_base=base, policy_head={**base, "mode": "enforce"},
        ))
        output = []
        coord = al.Coordinator({
            "AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss",
            "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            "AI_GATEWAY_URL": "https://gateway.example.invalid/", "AI_GATEWAY_TOKEN": "synthetic-token",
            **(cfg or {}),
        }, token_fn=lambda *_: "t", client=lambda _: fake, out=output.append, brief_fn=lambda *_: "")
        captured = io.StringIO()
        with redirect_stderr(captured), redirect_stdout(captured), patch.object(
            al.urllib.request, "urlopen", side_effect=responses,
        ) as http:
            result = coord.evaluate(REPO, 1)
        self.assertNotIn("synthetic-token", captured.getvalue())
        self.assertNotIn("synthetic-token", json.dumps([output, fake.writes, coord._session_yellow_reviews]))
        states = [body["body"] for _, _, body in fake.writes if body and body.get("body", "").startswith(al.STATE_MARK)]
        self.assertTrue(states, result)
        state = json.loads(states[-1][len(al.STATE_MARK):states[-1].index(" -->")])
        log = state.get("yellow_review_log", [])
        self.assertEqual(coord._yellow_usage_snapshot(al.now(), current_st=state),
                         (len(log), round(sum(e["cost_usd"] for e in log), 6), ""))
        return result, state, [call.args[0] for call in http.call_args_list]

    @staticmethod
    def _gateway_response(headers, **review):
        content = json.dumps({"verdict": "approve", "max_severity": "NONE", **review})
        data = {"model": "deepseek-flash", "choices": [{"message": {"content": content}}]}
        response = io.BytesIO(json.dumps(data).encode())
        response.status = 200
        response.headers = headers
        return response

    def test_yellow_gateway_uses_actual_hop_and_caches_approval(self):
        for fallback, vendor, model, expected in (
            ("false", "gemini", "gemini-2.5-pro", "google"),
            ("true", "anthropic", "claude-sonnet-4-6", "anthropic"), ("false", "opencode_go", "glm-5.3", "zhipu"),
        ):
            with self.subTest(fallback=fallback):
                response = self._gateway_response({
                    "X-Gateway-Vendor": vendor, "X-Gateway-Model": model, "X-Gateway-Fallback": fallback,
                }, summary="synthetic-token")
                result, state, calls = self._gateway_evaluation([response], cfg={"GEMINI_API_KEY": "gem-key"})
                self.assertIn("merged", result)
                self.assertEqual(state["review_vendors"], sorted([expected, "openai"]))
                self.assertEqual(len(calls), 1)
                req = calls[0]
                self.assertEqual(req.full_url, "https://gateway.example.invalid/v1/chat/completions")
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(json.loads(req.data)["model"], "review")
                self.assertEqual(req.get_header("Authorization"), "Bearer synthetic-token")
                self.assertNotIn("Authorization", req.headers)  # never copied to a redirect
                verdict, = state["yellow_reviews"][SHA]
                entry, = state["yellow_review_log"]
                self.assertEqual((verdict["vendor"], verdict["reported_model"]), (expected, model))
                self.assertEqual((entry["slot"], entry["vendor"], entry["model"]), ("gateway.review", expected, model))
                self.assertEqual(entry["cost_usd"], verdict["estimated_cost_usd"])
                self.assertGreater(entry["cost_usd"], 0)
                self.assertEqual(self._gateway_evaluation([], previous=state)[2], [])

    def test_yellow_gateway_unverified_hops_do_not_vote(self):
        for headers in (
            {}, {"x-gateway-vendor": "google"}, {"x-gateway-model": "gemini-2.5-pro"}, {"x-gateway-vendor": "anthropic", "x-gateway-model": "gemini-2.5-pro"},
            {"x-gateway-vendor": "other", "x-gateway-model": "other/review"},
            {"x-gateway-vendor": "codex", "x-gateway-model": "gpt-6-luna"},
            *({"x-gateway-vendor": "opencode_go", "x-gateway-model": m} for m in ("gpt-6-luna", "unknown-1")),
            {"x-gateway-vendor": "google", "x-gateway-model": "gemini-2.5-pro", "X-Gateway-Model": "gpt-6-luna"},
        ):
            with self.subTest(headers=headers):
                response = self._gateway_response(headers, summary="private body", _reported_model="deepseek-flash")
                result, state, calls = self._gateway_evaluation([response])
                self.assertIn("needs human (YELLOW)", result)
                self.assertIn("gateway.review:", result)
                self.assertNotIn("private body", json.dumps(state))
                self.assertEqual(len(calls), 1)
                self.assertEqual(state["yellow_reviews"][SHA][0]["state"], "skipped")
                self.assertGreater(state["yellow_review_log"][0]["cost_usd"], 0)

    def test_yellow_gateway_rejects_vendor_already_on_head(self):
        previous = {"yellow_reviews": {SHA: [{"vendor": "google", "state": "expired"}]}}
        headers = {"x-gateway-vendor": "gemini", "x-gateway-model": "gemini-2.5-pro"}
        result, state, _ = self._gateway_evaluation([self._gateway_response(headers)], previous=previous)
        self.assertIn("gateway.review: excluded vendor", result)
        self.assertEqual(state["yellow_reviews"][SHA][-1]["state"], "skipped")

    def test_yellow_gateway_block_does_not_fall_through(self):
        headers = {"x-gateway-vendor": "google", "x-gateway-model": "gemini-2.5-pro"}
        result, state, calls = self._gateway_evaluation(
            [self._gateway_response(headers, findings=[{"severity": "HIGH"}])], cfg={"ANTHROPIC_API_KEY": "ant-key"},
        )
        self.assertIn("disagreed", result)
        self.assertEqual(state["yellow_reviews"][SHA][0]["state"], "block")
        self.assertEqual(len(calls), 1)

    def test_yellow_gateway_failure_charged_once_without_retry(self):
        for error in (TimeoutError("synthetic-token"), urllib.error.HTTPError("", 503, "synthetic-token", {}, io.BytesIO())):
            with self.subTest(error=type(error).__name__):
                result, state, calls = self._gateway_evaluation([error])
                if isinstance(error, urllib.error.HTTPError):
                    self.assertTrue(error.fp.closed)
                self.assertIn("needs human (YELLOW)", result)
                self.assertEqual(len(calls), 1)
                entry, = state["yellow_review_log"]
                self.assertEqual(entry["slot"], "gateway.review")
                self.assertGreater(entry["cost_usd"], 0)
                self.assertEqual(self._gateway_evaluation([], previous=state)[2], [])
                # The cached slot alone also prevents retry when the escalation flag is absent.
                for key in ("yellow_reviews", "yellow_review_log"):
                    self.assertEqual(self._gateway_evaluation([], previous={key: state[key]})[2], [])

    def test_yellow_gateway_skip_allows_direct_candidate_within_caps(self):
        cfg = {"ANTHROPIC_API_KEY": "ant-key"}
        direct = io.BytesIO(json.dumps({"content": [{"type": "text", "text": '{"verdict":"approve"}'}]}).encode())
        direct.status = 200
        result, state, calls = self._gateway_evaluation(
            [self._gateway_response({}), direct], cfg=cfg,
        )
        self.assertIn("merged", result)
        self.assertEqual([e["slot"] for e in state["yellow_review_log"]], ["gateway.review", "quant_api.anthropic"])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("synthetic-token", str(calls[1].header_items()))
        gateway_cost = state["yellow_review_log"][0]["cost_usd"]
        for cap, message in (
            ({"AGENTOPS_YELLOW_DAILY_CAP": "1"}, "daily review cap reached"),
            ({"AGENTOPS_YELLOW_MONTHLY_BUDGET_USD": str(gateway_cost)}, "monthly review budget ceiling"),
        ):
            result, _, calls = self._gateway_evaluation([self._gateway_response({})], cfg={**cfg, **cap})
            self.assertIn(message, result)
            self.assertEqual(len(calls), 1)

    def test_yellow_api_review_requires_same_head_after_call(self):
        base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": []}
        for slot in ("gateway.review", "quant_api.anthropic"):
            for refreshed in ({"head": {"sha": SHA2}}, al.ApiError("unavailable"), None, {"head": {}}):
                with self.subTest(slot=slot, refreshed=refreshed):
                    fake = FakeRefGitHub(self._base_routes(
                        pr_files=[make_file(".github/governance/policy.json", '-"report-only"\n+"enforce"')],
                        comments=[self._codex_comment()], policy_base=base, policy_head={**base, "mode": "enforce"},
                    ))
                    cfg = {
                        "AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss",
                        "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                        "ANTHROPIC_API_KEY": "ant-key",
                    }
                    if slot == "gateway.review":
                        cfg.update(AI_GATEWAY_URL="https://gateway.example.invalid/", AI_GATEWAY_TOKEN="synthetic-token")
                    calls = []

                    def review(ep, *_):
                        calls.append(ep["source_slot"])
                        approval = {"verdict": "approve", "max_severity": "NONE"}
                        if ep["source_slot"] == "gateway.review":
                            return json.dumps(approval), {"x-gateway-vendor": "google", "x-gateway-model": "gemini-2.5-pro"}
                        return approval

                    def get(path):
                        if calls and path == f"/repos/{REPO}/pulls/1":
                            if isinstance(refreshed, Exception):
                                raise refreshed
                            return refreshed
                        return fake._get(path)

                    coord = al.Coordinator(cfg, token_fn=lambda *_: "t", client=lambda _: fake, out=lambda *_: None,
                                           yellow_review_fn=review, brief_fn=lambda *_: "")
                    with patch.object(fake, "get", side_effect=get):
                        result = coord.evaluate(REPO, 1)
                    self.assertEqual(result, "wait")
                    self.assertEqual(calls, [slot])
                    # The only write is the usage state, with no approval, merge or Owner card.
                    (method, path, body), = fake.writes
                    self.assertEqual((method, path), ("POST", f"/repos/{REPO}/issues/1/comments"))
                    self.assertTrue(body["body"].startswith(al.STATE_MARK))
                    state = json.loads(body["body"][len(al.STATE_MARK):body["body"].index(" -->")])
                    self.assertFalse(state.get("yellow_reviews"))
                    self.assertFalse(state.get("yellow_escalated"))
                    self.assertFalse(state.get("auto_approved"))
                    self.assertNotIn("review_vendors", state)
                    entry, = state["yellow_review_log"]
                    self.assertEqual((entry["slot"], entry["sha"]), (slot, SHA[:12]))
                    self.assertGreater(entry["cost_usd"], 0)
                    self.assertEqual(coord._yellow_usage_snapshot(al.now()), (1, entry["cost_usd"], ""))
                    # A failed read can leave the same head in place. The saved attempt must still veto a retry.
                    if isinstance(refreshed, al.ApiError):
                        fake.routes[path].append({
                            "id": 99, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, **body,
                        })
                        coord.evaluate(REPO, 1)
                        self.assertEqual(calls.count(slot), 1)

    def test_yellow_policy_tightening_auto_approves_with_codex_plus_reused_vendor_b_without_card(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        calls = []

        def fake_yellow_review(ep, sys_p, usr_p):
            calls.append(ep)
            return {"verdict": "approve", "max_severity": "NONE", "should_be_red": False, "summary": "strictly tightens mode"}

        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                # Reuses existing OpenCode review_cross as Priority 1 (no AGENTOPS_YELLOW_REVIEWER_*!)
                "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/kimi-k3.1-pro",
                "OPENCODE_API_KEY": "oc-test-key",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=fake_yellow_review,
        )
        res = coord.evaluate(REPO, 1)
        self.assertTrue(res.startswith("merged"), res)
        self.assertIn("(YELLOW)", res)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source_slot"], "opencode.review_cross")
        self.assertEqual(calls[0]["vendor"], "moonshot")
        # No Owner Decision Card posted!
        card_comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"]]
        self.assertEqual(card_comments, [])
        # State comment records YELLOW auto-approval & vendors for weekly/monthly audit.
        state_comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and al.STATE_MARK in w[2]["body"]]
        self.assertTrue(state_comments)
        st = json.loads(state_comments[-1][len(al.STATE_MARK):state_comments[-1].index(" -->")])
        self.assertEqual(st["tier"], "YELLOW")
        self.assertIs(st["auto_approved"], True)
        self.assertEqual(st["review_vendors"], ["moonshot", "openai"])

    def test_yellow_disagreement_escalates_once_as_single_card_and_never_loops(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        review_calls = []

        def fake_yellow_review(ep, sys_p, usr_p):
            review_calls.append(ep)
            return {"verdict": "block", "max_severity": "HIGH", "should_be_red": False, "summary": "unexpected side effect"}

        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=fake_yellow_review,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res)
        self.assertIn("disagreed", res)
        self.assertEqual(len(review_calls), 1)
        # Never labels agent:needs-fix (no fix-and-re-review loop!).
        added_labels = [w[2]["labels"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/labels")]
        self.assertFalse(any("agent:needs-fix" in lbs for lbs in added_labels))
        self.assertTrue(any("needs-human" in lbs for lbs in added_labels))
        # Decision card includes YELLOW tier.
        card = next(w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"])
        self.assertIn("- **Notification tier**: YELLOW", card)
        self.assertIn('"tier": "YELLOW"', card)
        self.assertIn("Add `owner-approved`", card)

        # Even if re-evaluated on a new head commit, yellow_escalated stays True -> NEVER loops or re-calls reviewer!
        state_body = next(w[2]["body"] for w in reversed(fake.writes) if w[0] == "POST" and w[1].endswith("/comments") and al.STATE_MARK in w[2]["body"])
        fake2 = FakeRefGitHub(self._base_routes(
            pr_files=[fobj],
            comments=[
                {"id": 99, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": state_body},
                self._codex_comment(sha=SHA2),
            ],
            policy_base=p_base,
            policy_head=p_head,
            pr_over={"head": {"sha": SHA2, "ref": "chore/tighten", "repo": {"full_name": REPO}}},
            extra={
                f"/repos/{REPO}/commits/{SHA2}/check-runs": {"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]},
                f"/repos/{REPO}/commits/{SHA2}/statuses": [{"context": "risk-gate", "state": "success", "description": "R1: cleared", "creator": {"login": "github-actions[bot]"}}],
                f"/repos/{REPO}/contents/.github/governance/policy.json?ref={SHA2}": b64(p_head),
            },
        ))
        coord2 = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake2,
            out=lambda *_: None,
            yellow_review_fn=fake_yellow_review,
        )
        res2 = coord2.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res2)
        self.assertIn("no re-review loop", res2)
        self.assertEqual(len(review_calls), 1, "second reviewer must not be called again after YELLOW escalation")

    def test_yellow_rotation_makes_vendor_b_resolve_to_openai_and_escalates(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        called = []
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                # Model rotation moved both OpenCode review roles onto openai models!
                "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/gpt-6-luna",
                "OPENCODE_REVIEW_MODEL": "opencode-go/o3-mini",
                "OPENCODE_API_KEY": "oc-test-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=lambda *args: called.append(args) or {"verdict": "approve", "max_severity": "NONE", "should_be_red": False},
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res)
        self.assertIn("same vendor 'openai'", res)
        self.assertEqual(called, [], "rotated openai Vendor B must be skipped and never auto-approve on one vendor")
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

        # Also test runtime reported_model rotation: endpoint configured as kimi-k3.1-pro,
        # but API response reports gpt-6-luna (openai) -> quorum rejects same vendor and escalates!
        fake_rt = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        coord_rt = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/kimi-k3.1-pro",
                "OPENCODE_API_KEY": "oc-test-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_rt,
            out=lambda *_: None,
            yellow_review_fn=lambda *_: {
                "_reported_model": "gpt-6-luna",
                "verdict": "approve",
                "max_severity": "NONE",
                "should_be_red": False,
            },
        )
        res_rt = coord_rt.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res_rt)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_rt.writes))

    def test_yellow_daily_cap_and_monthly_budget_cap_escalate_without_retry(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')

        # 1) Daily cap hit (3/3 already used today) -> escalate YELLOW immediately, 0 reviewer calls!
        fake_daily = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        calls_daily = []
        coord_daily = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
                "AGENTOPS_YELLOW_DAILY_CAP": "3",
                "AGENTOPS_YELLOW_MONTHLY_BUDGET_USD": "5.0",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_daily,
            out=lambda *_: None,
            yellow_review_fn=lambda *a: calls_daily.append(a) or {"verdict": "approve", "max_severity": "NONE", "should_be_red": False},
            yellow_usage_fn=lambda _dt: (3, 0.25),
        )
        res_daily = coord_daily.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res_daily)
        self.assertIn("daily review cap reached", res_daily)
        self.assertEqual(calls_daily, [])
        self.assertFalse(any(w[0] == "POST" and w[1].endswith("/labels") and "agent:needs-fix" in w[2]["labels"] for w in fake_daily.writes))

        # 2) Monthly budget ceiling hit ($5.00/$5.00 used this month) -> escalate YELLOW immediately, 0 reviewer calls!
        fake_budget = FakeRefGitHub(self._base_routes(
            pr_files=[fobj], comments=[self._codex_comment()], policy_base=p_base, policy_head=p_head,
        ))
        calls_budget = []
        coord_budget = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
                "AGENTOPS_YELLOW_DAILY_CAP": "10",
                "AGENTOPS_YELLOW_MONTHLY_BUDGET_USD": "5.0",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_budget,
            out=lambda *_: None,
            yellow_review_fn=lambda *a: calls_budget.append(a) or {"verdict": "approve", "max_severity": "NONE", "should_be_red": False},
            yellow_usage_fn=lambda _dt: (1, 5.0),
        )
        res_budget = coord_budget.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res_budget)
        self.assertIn("monthly review budget ceiling reached", res_budget)
        self.assertEqual(calls_budget, [])

    def test_supervised_funds_path_merges_via_agent_approved_while_unattended_is_red(self):
        ib_file = make_file(
            "src/interactive_brokers_platform/application/rebalance.py",
            "@@ -1,1 +1,1 @@\n-round_step = 1\n+round_step = 2\n",
        )
        # 1) Coordinator-supervised business PR WITH positive GitHub /activity proof -> GREEN, labels agent-approved (no card!).
        supervised_activity = [{
            "id": 5001,
            "activity_type": "branch_creation",
            "ref": "refs/heads/feat/ib-rebalance-step",
            "before": "0" * 40,
            "after": SHA,
            "timestamp": "2026-12-14T10:00:00Z",
            "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
        }]
        fake_sup = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={"head": {"sha": SHA, "ref": "feat/ib-rebalance-step", "repo": {"full_name": REPO}}},
            extra={
                f"/repos/{REPO}/activity": supervised_activity,
                f"/repos/{REPO}/commits/{SHA}/statuses": [{
                    "context": "risk-gate", "state": "failure",
                    "description": "R2: needs agent-approved or owner-approved",
                    "creator": {"login": "github-actions[bot]"},
                }],
            },
        ))
        coord_sup = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_sup,
            out=lambda *_: None,
        )
        res_sup = coord_sup.evaluate(REPO, 1)
        self.assertEqual(res_sup, "labeled agent-approved")
        card_comments = [w[2]["body"] for w in fake_sup.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"]]
        self.assertEqual(card_comments, [])

        # 1b) Builder-identity funds-path PR WITHOUT supervision proof (missing /activity) -> RED card!
        fake_no_proof = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={"head": {"sha": SHA, "ref": "feat/ib-rebalance-step", "repo": {"full_name": REPO}}},
        ))
        res_no_proof = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_no_proof,
            out=lambda *_: None,
        ).evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_no_proof)
        self.assertIn("lacks supervision proof", res_no_proof)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_no_proof.writes))

        # 1c) Autofix commit pushed on top of a supervised funds-path PR (no claim/label/prefix) -> RED card!
        autofix_activity = [
            {
                "id": 5001,
                "activity_type": "branch_creation",
                "ref": "refs/heads/feat/ib-rebalance-step",
                "before": "0" * 40,
                "after": "d" * 40,
                "timestamp": "2026-12-14T10:00:00Z",
                "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            },
            {
                "id": 5002,
                "activity_type": "push",
                "ref": "refs/heads/feat/ib-rebalance-step",
                "before": "d" * 40,
                "after": SHA,
                "timestamp": "2026-12-14T10:05:00Z",
                "actor": {"login": "agentops-autofix[bot]", "type": "Bot"},
            },
        ]
        fake_af_push = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={"head": {"sha": SHA, "ref": "feat/ib-rebalance-step", "repo": {"full_name": REPO}}},
            extra={f"/repos/{REPO}/activity": autofix_activity},
        ))
        res_af_push = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_af_push,
            out=lambda *_: None,
        ).evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_af_push)
        self.assertIn("agentops-autofix[bot]", res_af_push)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_af_push.writes))

        # 2) Unattended qsl-ai-fixer[bot] PR on ai-fix/issue-99 touching exact same IB file -> RED card!
        fake_unatt = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={
                "user": {"login": "qsl-ai-fixer[bot]", "type": "Bot"},
                "head": {"sha": SHA, "ref": "ai-fix/issue-99", "repo": {"full_name": REPO}},
            },
        ))
        coord_unatt = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_AUTHORS": "cgl-agent-builder[bot] qsl-ai-fixer[bot]",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_unatt,
            out=lambda *_: None,
        )
        res_unatt = coord_unatt.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_unatt)
        self.assertIn("unattended AI", res_unatt)
        card = next(w[2]["body"] for w in fake_unatt.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"])
        self.assertIn("- **Notification tier**: RED", card)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_unatt.writes))

        # 3) Unattended builder-autofix claim comment on exact same IB PR -> RED card!
        autofix_comment = {
            "id": 77,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "body": '<!-- agentops-claim {"agent":"actions-autofix@github","head":"aaaaaaaaaaaa","until":"2099-01-01T00:00:00Z"} -->\nClaimed by `actions-autofix@github`.',
        }
        fake_af = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[autofix_comment, self._codex_comment()],
            pr_over={"head": {"sha": SHA, "ref": "feat/ib-rebalance-step", "repo": {"full_name": REPO}}},
        ))
        res_af = coord_sup.evaluate(REPO, 1) if False else al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake_af,
            out=lambda *_: None,
        ).evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_af)
        self.assertIn("actions-autofix@github", res_af)

    def test_red_always_escalates_to_owner_with_ai_pre_audit_even_if_both_vendors_clean(self):
        funds_file = make_file("src/trading/orders.py", "@@ -1,1 +1,1 @@\n-max_loss = 100\n+max_loss = 200\n")
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[funds_file],
            comments=[
                self._codex_comment(),
                {
                    "id": 11,
                    "user": {"login": "deepseek-reviewer[bot]", "type": "Bot"},
                    "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA}","status":"completed","unresolved_findings":false}}}} -->',
                },
            ],
        ))
        briefs = []
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot] deepseek-reviewer[bot]",
                "AGENTOPS_TELEGRAM_LOCALE": "en",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            brief_fn=lambda sys_p, usr_p: (briefs.append((sys_p, usr_p)) or "Raises trading loss limit; high financial risk; hold for owner"),
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        self.assertEqual(len(briefs), 1)
        self.assertIn("Notification tier: RED", briefs[0][1])
        card = next(w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"])
        self.assertIn("- **Notification tier**: RED", card)
        self.assertIn("- **Independent diff brief**: Raises trading loss limit", card)
        self.assertIn('"tier": "RED"', card)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

    def test_yellow_required_mode_high_finding_escalates_without_needs_fix_loop(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "ai_review": "required", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj],
            comments=[self._codex_comment(unresolved=True, severity="HIGH")],
            policy_base=p_base,
            policy_head=p_head,
        ))
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (YELLOW)", res)
        added_labels = [w[2]["labels"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/labels")]
        self.assertFalse(any("agent:needs-fix" in lbs for lbs in added_labels))

    def test_red_urgency_immediate_vs_daily_digest(self):
        from gates.notification_tier import URGENCY_DAILY_DIGEST, URGENCY_IMMEDIATE, classify_red_urgency
        # Immediate: money/trading, secrets/IAM, production deploys, rule loosening, incidents, uncertain.
        for cat in ("money_trading", "secrets_iam", "production_deploy", "rule_loosening", "uncertain", "coordinator_self"):
            self.assertEqual(classify_red_urgency(TIER_RED, [cat]), URGENCY_IMMEDIATE)
        self.assertEqual(classify_red_urgency(TIER_RED, ["governance_code"], reason="no progress (3 pushes)"), URGENCY_IMMEDIATE)
        # Non-urgent RED: non-loosening governance code / owner paths / non-deploy workflow edits -> daily_digest.
        self.assertEqual(classify_red_urgency(TIER_RED, ["governance_code"], reason="changes governance code `gates/x.py`"), URGENCY_DAILY_DIGEST)
        self.assertEqual(classify_red_urgency(TIER_RED, ["owner_path"], reason="changes owner paths: config/foo.json"), URGENCY_DAILY_DIGEST)
        # Mixed urgent + non-urgent -> immediate (fail closed).
        self.assertEqual(classify_red_urgency(TIER_RED, ["governance_code", "secrets_iam"]), URGENCY_IMMEDIATE)
        # should_be_red stays immediate.
        self.assertEqual(classify_red_urgency(TIER_RED, ["should_be_red"]), URGENCY_IMMEDIATE)
        self.assertEqual(classify_red_urgency(TIER_RED, ["owner_path"], reason="audit should_be_red"), URGENCY_IMMEDIATE)

    def test_urgent_checks_run_before_owner_paths_and_dedupe_by_head_and_urgency(self):
        from gates.notification_tier import URGENCY_DAILY_DIGEST, URGENCY_IMMEDIATE
        # A file matching owner_paths that ALSO touches secrets/IAM must classify immediate, not daily_digest.
        res = classify_pr_tier(
            repo="Org/App",
            pr={"head": {"sha": "a" * 40, "ref": "feat/x"}, "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"}},
            pr_files=[
                {
                    "filename": ".github/workflows/ci.yml",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "changes": 1,
                    "patch": "@@ -1,1 +1,2 @@\n permissions: read-all\n+env: ${{ secrets.PROD_KEY }}\n",
                }
            ],
            pol={"owner_paths": [".github/workflows/"]},
            head_contents={".github/workflows/ci.yml": "permissions: read-all\nenv: ${{ secrets.PROD_KEY }}\n"},
        )
        self.assertEqual(res["tier"], TIER_RED)
        self.assertEqual(res["urgency"], URGENCY_IMMEDIATE)
        self.assertIn("secrets_iam", res["categories"])

        # Dedupe by head_sha + urgency in Coordinator.escalate:
        posted = []
        class MiniGH:
            def call(self, method, path, body=None):
                if method == "POST" and path.endswith("/comments") and body and "@boss needs a human:" in body.get("body", ""):
                    posted.append(body["body"])
                return 200, {}
            def pages(self, path):
                return []
        coord = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss"}, token_fn=lambda *_: "t", client=lambda _: MiniGH(), out=lambda *_: None)
        gh = MiniGH()
        st = {}
        ctx_digest = {"pr": {"head": {"sha": "a" * 40}, "title": "t"}, "pr_files": [], "tier": TIER_RED, "categories": ["owner_path"]}
        coord.escalate(gh, "acme/app", 1, set(), None, st, "changes owner paths", context=ctx_digest)
        self.assertEqual(len(posted), 1)
        # Same reason + same head + same urgency -> deduped.
        coord.escalate(gh, "acme/app", 1, {"needs-human"}, None, st, "changes owner paths", context=ctx_digest)
        self.assertEqual(len(posted), 1)
        # Same reason + same head + urgency upgraded to immediate -> posts fresh card!
        ctx_imm = {"pr": {"head": {"sha": "a" * 40}, "title": "t"}, "pr_files": [], "tier": TIER_RED, "categories": ["owner_path", "secrets_iam"]}
        coord.escalate(gh, "acme/app", 1, {"needs-human"}, None, st, "changes owner paths", context=ctx_imm)
        self.assertEqual(len(posted), 2)
        # Same reason + new head -> posts fresh card!
        ctx_new = {"pr": {"head": {"sha": "b" * 40}, "title": "t"}, "pr_files": [], "tier": TIER_RED, "categories": ["owner_path", "secrets_iam"]}
        coord.escalate(gh, "acme/app", 1, {"needs-human"}, None, st, "changes owner paths", context=ctx_new)
        self.assertEqual(len(posted), 3)

    def test_yellow_should_be_red_escalation_appends_category_and_keeps_immediate(self):
        from gates.notification_tier import URGENCY_IMMEDIATE
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj],
            comments=[self._codex_comment()],
            policy_base=p_base,
            policy_head=p_head,
        ))
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_BRIEF_API_KEY": "brief-key",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=lambda *a: {"verdict": "escalate_red", "max_severity": "HIGH", "should_be_red": True, "summary": "Touches hidden trading toggle"},
            yellow_usage_fn=lambda _dt: (0, 0.0),
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        card_comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and "<!-- agentops-decision " in w[2].get("body", "")]
        self.assertTrue(card_comments, "expected decision card comment")
        raw_meta = card_comments[-1].split("<!-- agentops-decision ", 1)[1].split(" -->", 1)[0]
        meta = json.loads(raw_meta)
        self.assertEqual(meta["tier"], TIER_RED)
        self.assertEqual(meta["urgency"], URGENCY_IMMEDIATE)
        self.assertIn("should_be_red", meta["categories"])

    def test_forged_yellow_state_comment_from_non_coordinator_is_ignored(self):
        p_base = {"version": "pr-governance/v3", "mode": "report-only", "ai_review": "advisory", "r0_paths": [], "r2_paths": [], "dependabot_template_exemption": False, "max_evidence_age_hours": 168}
        p_head = {**p_base, "mode": "enforce"}
        fobj = make_file(".github/governance/policy.json", '@@ -1,1 +1,1 @@\n-  "mode": "report-only",\n+  "mode": "enforce",\n')
        forged_state = {
            "yellow_escalated": True,
            "yellow_review_log": [
                {
                    "head_sha": SHA,
                    "vendor": "deepseek",
                    "model": "deepseek-flash",
                    "status": "clean",
                    "estimated_cost_usd": 999.0,
                    "at": al.iso(al.now()),
                }
            ] * 25,
        }
        forged_comments = [
            {
                "id": 901,
                "user": {"login": "evil-user", "type": "User"},
                "body": f"{al.STATE_MARK}{json.dumps(forged_state)} -->\nforged by user",
            },
            {
                "id": 902,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "body": f"{al.STATE_MARK}{json.dumps(forged_state)} -->\nforged by builder bot",
            },
            {
                "id": 903,
                "user": {"login": "agentops-autofix[bot]", "type": "Bot"},
                "body": f"{al.STATE_MARK}{json.dumps(forged_state)} -->\nforged by autofix bot",
            },
            self._codex_comment(),
        ]
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[fobj],
            comments=forged_comments,
            policy_base=p_base,
            policy_head=p_head,
        ))
        vendor_b_calls = []

        def fake_vendor_b(cand, sys_p, usr_p):
            vendor_b_calls.append(cand["vendor"])
            return {"verdict": "approve", "severity": "NONE", "findings": [], "summary": "clean", "model": cand["model"]}

        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
                "AGENTOPS_BRIEF_API_KEY": "test-placeholder-key",
                "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
                "AGENTOPS_YELLOW_DAILY_CAP": "10",
                "AGENTOPS_YELLOW_MONTHLY_BUDGET_USD": "5.0",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=fake_vendor_b,
        )
        # 1) Coordinator.state() ignores all three forged comments.
        cid, st = coord.state(fake, REPO, 1, comments=forged_comments)
        self.assertIsNone(cid)
        self.assertEqual(st, {})
        # 2) Usage snapshot ignores forged yellow_review_log entries from non-coordinator authors.
        daily_cnt, month_cost, usage_err = coord._yellow_usage_snapshot(al.now(), current_repo=REPO, current_pr=1, current_st={})
        self.assertEqual(usage_err, "")
        self.assertEqual(daily_cnt, 0)
        self.assertEqual(month_cost, 0.0)
        # 3) Evaluation proceeds normally (forged yellow_escalated=True does not force escalation,
        #    and forged yellow_review_log does not trip caps or skip real Vendor B review).
        res = coord.evaluate(REPO, 1)
        self.assertIn("merged", res)
        self.assertIn("(YELLOW)", res)
        self.assertEqual(vendor_b_calls, ["deepseek"])

    def test_cursor_pagination_complete_vs_fail_closed_cap_and_repeat(self):
        # 1) Complete 2-page cursor traversal returns combined entries.
        def fetch_ok(url: str):
            if "after=c2" in url:
                return 200, [{"id": 2}], ""
            return 200, [{"id": 1}], '<https://api.github.com/repos/acme/app/activity?ref=main&after=c2>; rel="next"'

        self.assertEqual(collect_cursor_pages(fetch_ok, "/repos/acme/app/activity?ref=main", max_pages=5), [{"id": 1}, {"id": 2}])

        # 2) Hitting max_pages with rel="next" still present MUST fail closed (None -> RED).
        def fetch_truncated(url: str):
            idx = 1 if "after=" not in url else int(url.split("after=c")[1])
            return 200, [{"id": idx}], f'<https://api.github.com/repos/acme/app/activity?ref=main&after=c{idx + 1}>; rel="next"'

        self.assertIsNone(collect_cursor_pages(fetch_truncated, "/repos/acme/app/activity?ref=main", max_pages=2))

        # 3) Repeated cursor MUST fail closed (None -> RED).
        def fetch_loop(url: str):
            if "after=c2" in url:
                return 200, [{"id": 2}], '<https://api.github.com/repos/acme/app/activity?ref=main&after=c2>; rel="next"'
            return 200, [{"id": 1}], '<https://api.github.com/repos/acme/app/activity?ref=main&after=c2>; rel="next"'

        self.assertIsNone(collect_cursor_pages(fetch_loop, "/repos/acme/app/activity?ref=main", max_pages=5))

        # 4) Coordinator with truncated cursor pagination classifies funds-path PR as RED.
        ib_file = make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n")
        fake_trunc = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={"head": {"sha": SHA, "ref": "feat/ib-pag", "repo": {"full_name": REPO}}},
        ))
        fake_trunc.cursor_pages = lambda path, max_pages=10: None  # simulates truncated/looped pagination
        res_trunc = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]"},
            token_fn=lambda *_: "t", client=lambda _: fake_trunc, out=lambda *_: None,
        ).evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_trunc)
        self.assertIn("lacks supervision proof", res_trunc)

    def test_ambiguous_activity_timestamps_and_missing_later_actor_fail_closed(self):
        ib_file = make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n")
        pr_obj = {"changed_files": 1, "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"}, "head": {"sha": SHA, "ref": "feat/ib-ambig"}, "labels": []}
        ref = "refs/heads/feat/ib-ambig"
        builder = {"login": "cgl-agent-builder[bot]", "type": "Bot"}
        cases = [
            ("head-missing-timestamp", [
                {"id": 100, "activity_type": "push", "ref": ref, "after": SHA, "actor": builder},
            ]),
            ("head-naive-timestamp", [
                {"id": 100, "activity_type": "push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00", "actor": builder},
            ]),
            ("later-push-missing-actor", [
                {"id": 100, "activity_type": "branch_creation", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
                {"id": 101, "activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:05:00Z", "actor": None},
            ]),
            ("other-branch-push-missing-timestamp", [
                {"id": 100, "activity_type": "branch_creation", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
                {"id": 101, "activity_type": "push", "ref": ref, "after": SHA2, "actor": builder},
            ]),
        ]
        for label, act in cases:
            with self.subTest(case=label):
                res = classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=act, owner_login="boss")
                self.assertEqual(res["tier"], TIER_RED, res)
                self.assertFalse(res["supervision_proof"]["verified"])

    def test_repeated_sha_force_push_rebase_and_same_second_push_ordering(self):
        ib_file = make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n")
        pr_obj = {"changed_files": 1, "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"}, "head": {"sha": SHA, "ref": "feat/ib-order"}, "labels": []}
        ref = "refs/heads/feat/ib-order"
        builder = {"login": "cgl-agent-builder[bot]", "type": "Bot"}
        autofix = {"login": "agentops-autofix[bot]", "type": "Bot"}
        owner = {"login": "boss", "type": "User"}

        # 1) Force-push restoring earlier SHA after autofix push -> latest confirmable head push is Builder @ 10:10 -> GREEN.
        force_push_restore = [
            {"id": 100, "activity_type": "branch_creation", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
            {"id": 101, "activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:05:00Z", "actor": autofix},
            {"id": 102, "activity_type": "force_push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:10:00Z", "actor": builder},
        ]
        res_fp_ok = classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=force_push_restore, owner_login="boss")
        self.assertEqual(res_fp_ok["tier"], TIER_GREEN, res_fp_ok)

        # 2) Repeated SHA where latest force-push is Autofix -> RED.
        force_push_af = [
            {"id": 100, "activity_type": "branch_creation", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
            {"id": 101, "activity_type": "force_push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:05:00Z", "actor": autofix},
        ]
        res_fp_af = classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=force_push_af, owner_login="boss")
        self.assertEqual(res_fp_af["tier"], TIER_RED, res_fp_af)

        # 3) Owner rebase (force_push of new SHA) supersedes earlier autofix push -> GREEN.
        owner_rebase = [
            {"id": 200, "activity_type": "branch_creation", "ref": ref, "after": "c" * 40, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
            {"id": 201, "activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:05:00Z", "actor": autofix},
            {"id": 202, "activity_type": "force_push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:10:00Z", "actor": owner},
        ]
        res_rebase = classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=owner_rebase, owner_login="boss")
        self.assertEqual(res_rebase["tier"], TIER_GREEN, res_rebase)

        # 4) Same-second pushes: Autofix higher ID after Builder -> RED; Builder higher ID after Autofix -> GREEN; missing ID -> RED.
        same_sec_af_later = [
            {"id": 300, "activity_type": "push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
            {"id": 301, "activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:00:00Z", "actor": autofix},
        ]
        self.assertEqual(classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=same_sec_af_later, owner_login="boss")["tier"], TIER_RED)

        same_sec_builder_later = [
            {"id": 300, "activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:00:00Z", "actor": autofix},
            {"id": 301, "activity_type": "force_push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
        ]
        self.assertEqual(classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=same_sec_builder_later, owner_login="boss")["tier"], TIER_GREEN)

        same_sec_missing_id = [
            {"activity_type": "push", "ref": ref, "after": SHA, "timestamp": "2026-12-14T10:00:00Z", "actor": builder},
            {"activity_type": "push", "ref": ref, "after": SHA2, "timestamp": "2026-12-14T10:00:00Z", "actor": autofix},
        ]
        self.assertEqual(classify_pr_tier(repo=REPO, pr=pr_obj, pr_files=[ib_file], pol={}, push_activity=same_sec_missing_id, owner_login="boss")["tier"], TIER_RED)

    def test_behind_funds_path_pr_skips_auto_update_branch_and_posts_note(self):
        ib_file = make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-round_step = 1\n+round_step = 2\n")
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={
                "mergeable_state": "behind",
                "head": {"sha": SHA, "ref": "feat/ib-behind", "repo": {"full_name": REPO}},
            },
        ))
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("skipped automatic branch update", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/update-branch") for w in fake.writes))
        self.assertFalse(any(w[0] == "POST" and w[1].endswith("/labels") and "agent:needs-fix" in (w[2] or {}).get("labels", []) for w in fake.writes))
        notes = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
        self.assertTrue(any("skipped automatic update-branch" in body and "Builder" in body and "Owner" in body for body in notes), notes)

    def test_owner_approved_behind_funds_path_pr_skips_auto_update_branch(self):
        ib_file = make_file("src/interactive_brokers_platform/application/rebalance.py", "@@ -1,1 +1,1 @@\n-round_step = 1\n+round_step = 2\n")
        ib_file["sha"] = "9" * 40
        owner_timeline = [
            {"event": "committed", "sha": SHA},
            {"id": 99, "event": "labeled", "label": {"name": "owner-approved"},
             "actor": {"login": "boss", "type": "User"}},
        ]
        fake = FakeRefGitHub(self._base_routes(
            pr_files=[ib_file],
            comments=[self._codex_comment()],
            pr_over={
                "mergeable_state": "behind",
                "changed_files": 1,
                "labels": [{"name": "owner-approved"}],
                "base": {"ref": "main", "sha": "b" * 40, "repo": {"default_branch": "main"}},
                "head": {"sha": SHA, "ref": "feat/ib-owner-behind", "repo": {"full_name": REPO}},
            },
            extra={f"/repos/{REPO}/issues/1/timeline": owner_timeline},
        ))
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("skipped automatic branch update", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/update-branch") for w in fake.writes))
        notes = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
        self.assertTrue(any("skipped automatic update-branch" in body and "Builder" in body and "Owner" in body for body in notes), notes)

    def test_behind_pr_with_incomplete_or_unreadable_file_list_skips_update_branch(self):
        benign = make_file("src/app.py", "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")
        benign["sha"] = "8" * 40
        owner_timeline = [
            {"event": "committed", "sha": SHA},
            {"id": 99, "event": "labeled", "label": {"name": "owner-approved"},
             "actor": {"login": "boss", "type": "User"}},
        ]
        owner_base_pr = {
            "mergeable_state": "behind",
            "labels": [{"name": "owner-approved"}],
            "base": {"ref": "main", "sha": "b" * 40, "repo": {"default_branch": "main"}},
        }
        thousand_benign = [
            {"filename": f"src/f{i}.py", "status": "modified", "sha": "8" * 40, "additions": 1, "deletions": 0}
            for i in range(1000)
        ]
        cases = [
            ("normal-truncated", [benign], {"mergeable_state": "behind", "changed_files": 2}, {}),
            ("normal-missing-changed-files", [benign], {"mergeable_state": "behind", "changed_files": None}, {}),
            ("normal-bool-changed-files", [benign], {"mergeable_state": "behind", "changed_files": True}, {}),
            ("normal-zero-changed-files", [benign], {"mergeable_state": "behind", "changed_files": 0}, {}),
            ("normal-over-1000-cap", thousand_benign, {"mergeable_state": "behind", "changed_files": 1001}, {}),
            ("normal-empty", [], {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("normal-unreadable", None, {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("normal-nonstring-filename", [{"filename": 123, "status": "modified", "sha": "8" * 40, "additions": 1, "deletions": 0}], {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("normal-rename-missing-prev", [{"filename": "src/new.py", "status": "renamed", "sha": "8" * 40, "additions": 0, "deletions": 0}], {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("normal-rename-nonstring-prev", [{"filename": "src/new.py", "previous_filename": ["src/old.py"], "status": "renamed", "sha": "8" * 40, "additions": 0, "deletions": 0}], {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("normal-rename-from-funds-path", [{"filename": "src/harmless.py", "previous_filename": "src/interactive_brokers_platform/application/rebalance.py", "status": "renamed", "sha": "8" * 40, "additions": 0, "deletions": 0}], {"mergeable_state": "behind", "changed_files": 1}, {}),
            ("owner-approved-truncated", [benign], {**owner_base_pr, "changed_files": 2}, {f"/repos/{REPO}/issues/1/timeline": owner_timeline}),
            ("owner-approved-missing-changed-files", [benign], {**owner_base_pr, "changed_files": None}, {f"/repos/{REPO}/issues/1/timeline": owner_timeline}),
            ("owner-approved-over-1000-cap", thousand_benign, {**owner_base_pr, "changed_files": 1001}, {f"/repos/{REPO}/issues/1/timeline": owner_timeline}),
            ("owner-approved-rename-missing-prev", [{"filename": "src/new.py", "status": "renamed", "sha": "8" * 40, "additions": 0, "deletions": 0}], {**owner_base_pr, "changed_files": 1}, {f"/repos/{REPO}/issues/1/timeline": owner_timeline}),
        ]
        for label, files_payload, pr_over, extra in cases:
            with self.subTest(case=label):
                fake = FakeRefGitHub(self._base_routes(
                    pr_files=files_payload if files_payload is not None else [benign],
                    comments=[self._codex_comment()],
                    pr_over={"head": {"sha": SHA, "ref": f"feat/{label}", "repo": {"full_name": REPO}}, **pr_over},
                    extra=extra,
                ))
                if files_payload is None:
                    orig_pages = fake.pages

                    def raising_pages(path, key=None, _orig=orig_pages):
                        if path.endswith("/files"):
                            raise al.ApiError("500 internal error")
                        return _orig(path, key)

                    fake.pages = raising_pages
                coord = al.Coordinator(
                    {
                        "AGENTOPS_OWNERS": "acme",
                        "AGENTOPS_OWNER_LOGIN": "boss",
                        "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
                    },
                    token_fn=lambda *_: "t",
                    client=lambda _: fake,
                    out=lambda *_: None,
                )
                res = coord.evaluate(REPO, 1)
                self.assertIn("skipped automatic branch update", res, label)
                self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/update-branch") for w in fake.writes), label)
                notes = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
                self.assertTrue(any("skipped automatic update-branch" in body for body in notes), notes)

    def test_noop_autofix_claim_does_not_poison_supervised_funds_path_pr(self):
        ib_file = make_file(
            "src/interactive_brokers_platform/application/v2_pilot_coverage.py",
            "@@ -1,1 +1,2 @@\n def check():\n+    return True\n",
        )
        supervised_pr = {
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "head": {"sha": SHA, "ref": "feat/pilot-observe-route"},
            "labels": [],
            "changed_files": 1,
        }
        autofix_claim = [{
            "user": {"login": "agentops-autofix[bot]", "type": "Bot"},
            "body": '<!-- agentops-claim {"agent":"actions-autofix@github","head":"65d3e277577a","until":"2099-01-01T00:00:00Z"} -->\nClaimed.',
        }]
        supervised_activity = [{
            "id": 100,
            "ref": "refs/heads/feat/pilot-observe-route",
            "after": SHA,
            "activity_type": "push",
            "timestamp": "2026-12-17T02:10:00Z",
            "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
        }]
        # Dedicated autofix bot posted a no-op claim, push_activity proves supervised push only -> GREEN!
        res_clean = classify_pr_tier(
            repo="QuantStrategyLab/InteractiveBrokersPlatform",
            pr=supervised_pr,
            pr_files=[ib_file],
            pol={},
            comments=autofix_claim,
            builder_login="cgl-agent-builder",
            autofix_login="agentops-autofix",
            push_activity=supervised_activity,
        )
        self.assertEqual(res_clean["tier"], TIER_GREEN, res_clean)
        self.assertFalse(res_clean["unattended"])

        # Same claim without push_activity fails closed to RED.
        res_no_act = classify_pr_tier(
            repo="QuantStrategyLab/InteractiveBrokersPlatform",
            pr=supervised_pr,
            pr_files=[ib_file],
            pol={},
            comments=autofix_claim,
            builder_login="cgl-agent-builder",
            autofix_login="agentops-autofix",
            push_activity=None,
        )
        self.assertEqual(res_no_act["tier"], TIER_RED, res_no_act)
        self.assertTrue(res_no_act["unattended"])

        # If autofix bot actually pushed ANY commit to the PR branch -> RED!
        mixed_activity = [
            {
                "id": 99,
                "ref": "refs/heads/feat/pilot-observe-route",
                "after": "65d3e277577a" + "0" * 28,
                "activity_type": "push",
                "timestamp": "2026-12-17T02:09:00Z",
                "actor": {"login": "agentops-autofix[bot]", "type": "Bot"},
            },
            *supervised_activity,
        ]
        res_pushed = classify_pr_tier(
            repo="QuantStrategyLab/InteractiveBrokersPlatform",
            pr=supervised_pr,
            pr_files=[ib_file],
            pol={},
            comments=autofix_claim,
            builder_login="cgl-agent-builder",
            autofix_login="agentops-autofix",
            push_activity=mixed_activity,
        )
        self.assertEqual(res_pushed["tier"], TIER_RED, res_pushed)
        self.assertTrue(res_pushed["unattended"])


if __name__ == "__main__":
    unittest.main()
