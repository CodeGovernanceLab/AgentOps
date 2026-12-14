"""Offline unit tests for bin/agentops-weekly-report and bin/agentops-monthly-audit."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


weekly = _load("agentops_weekly_report", "bin/agentops-weekly-report")
monthly = _load("agentops_monthly_audit", "bin/agentops-monthly-audit")


class WeeklyReportTests(unittest.TestCase):
    def test_parse_classify_group_and_format(self):
        coord_comment = {
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": '<!-- agentops-state {"auto_approved":true,"merged":"' + "a" * 40 + '","review_vendors":["deepseek","openai"],"tier":"YELLOW"} -->\n**Autoland:** merged',
        }
        st = weekly.parse_coordinator_state([coord_comment], "cgl-agent-coordinator")
        self.assertEqual(st["tier"], "YELLOW")

        pr_green = {
            "repo": "acme/app", "number": 11, "title": "Bump requests", "html_url": "https://github.com/acme/app/pull/11",
            "merged_at": "2026-12-10T10:00:00Z", "labels": [], "merged_by": {"login": "cgl-agent-coordinator[bot]"},
        }
        pr_yellow = {
            "repo": "acme/app", "number": 12, "title": "Pin PrGovernance", "html_url": "https://github.com/acme/app/pull/12",
            "merged_at": "2026-12-11T10:00:00Z", "labels": [], "merged_by": {"login": "cgl-agent-coordinator[bot]"},
        }
        pr_red = {
            "repo": "acme/app", "number": 13, "title": "Update deploy", "html_url": "https://github.com/acme/app/pull/13",
            "merged_at": "2026-12-12T10:00:00Z", "labels": [{"name": "owner-approved"}], "merged_by": {"login": "cgl-agent-coordinator[bot]"},
        }
        pr_human = {
            "repo": "acme/app", "number": 14, "title": "Manual merge", "html_url": "https://github.com/acme/app/pull/14",
            "merged_at": "2026-12-12T11:00:00Z", "labels": [], "merged_by": {"login": "boss"},
        }
        entries = [
            weekly.classify_merged_pr(pr_green, {"merged": "1" * 40, "tier": "GREEN", "auto_approved": True}),
            weekly.classify_merged_pr(pr_yellow, st),
            weekly.classify_merged_pr(pr_red, {"merged": "2" * 40, "tier": "RED", "auto_approved": False}),
            weekly.classify_merged_pr(pr_human, {}),
        ]
        entries = [e for e in entries if e is not None]
        self.assertEqual(len(entries), 3)
        groups = weekly.group_entries(entries)
        self.assertEqual([e["number"] for e in groups["GREEN"]], [11])
        self.assertEqual([e["number"] for e in groups["YELLOW_AUTO"]], [12])
        self.assertEqual([e["number"] for e in groups["OWNER_APPROVED"]], [13])

        md = weekly.format_weekly_markdown(groups, days=7, locale="en")
        self.assertIn("GREEN auto-merged: 1", md)
        self.assertIn("YELLOW auto-approved (2 vendors): 1", md)
        self.assertIn("deepseek, openai", md)
        tg = weekly.format_weekly_telegram(groups, days=7, locale="zh")
        self.assertIn("GREEN 自动合入 1", tg)
        self.assertIn("YELLOW 双审放行 1", tg)
        self.assertIn("deepseek+openai", tg)
        self.assertEqual(weekly.format_weekly_markdown({"GREEN": [], "YELLOW_AUTO": [], "OWNER_APPROVED": []}), "")

    def test_weekly_card_counts_by_tier_and_reason(self):
        import datetime as dt
        cutoff = dt.datetime(2026, 12, 8, 0, 0, tzinfo=dt.timezone.utc)
        comments = [
            {
                "id": 1,
                "created_at": "2026-12-10T10:00:00Z",
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": '@boss needs a human: touches production deploy workflow.\n- **Notification tier**: RED\n<!-- agentops-decision {"tier":"RED","urgency":"immediate","categories":["production_deploy"]} -->',
            },
            {
                "id": 2,
                "created_at": "2026-12-11T10:00:00Z",
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": '@boss needs a human: changes governance code/path `gates/x.py`.\n- **Notification tier**: RED\n<!-- agentops-decision {"tier":"RED","urgency":"daily_digest","categories":["governance_code"]} -->',
            },
            {
                "id": 3,
                "created_at": "2026-12-12T10:00:00Z",
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": '@boss needs a human: YELLOW reviewers disagreed.\n- **Notification tier**: YELLOW\n<!-- agentops-decision {"tier":"YELLOW"} -->',
            },
            {
                # Forged non-coordinator card must be ignored.
                "id": 4,
                "created_at": "2026-12-12T11:00:00Z",
                "user": {"login": "attacker", "type": "User"},
                "body": "@boss needs a human: forged card.\n- **Notification tier**: RED",
            },
            {
                # Older than cutoff must be ignored.
                "id": 5,
                "created_at": "2026-12-01T10:00:00Z",
                "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                "body": "@boss needs a human: old pin bump.\n- **Notification tier**: RED",
            },
        ]
        cards = weekly.parse_decision_cards(comments, "cgl-agent-coordinator", repo="acme/app", pr_number=7, cutoff=cutoff)
        self.assertEqual(len(cards), 3)
        summary = weekly.summarize_decision_cards(cards)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["by_tier"]["RED_IMMEDIATE"], 1)
        self.assertEqual(summary["by_tier"]["RED_DAILY_DIGEST"], 1)
        self.assertEqual(summary["by_tier"]["YELLOW_ESCALATED"], 1)
        self.assertEqual(summary["by_reason"]["production_deploy"], 1)
        self.assertEqual(summary["by_reason"]["governance_config"], 1)
        self.assertEqual(summary["by_reason"]["yellow_review"], 1)

        empty_groups = {"GREEN": [], "YELLOW_AUTO": [], "OWNER_APPROVED": []}
        md_en = weekly.format_weekly_markdown(empty_groups, days=7, locale="en", card_summary=summary)
        self.assertIn("Decision Cards Sent (3)", md_en)
        self.assertIn("RED immediate=1, RED daily_digest=1, YELLOW escalated=1", md_en)
        self.assertIn("production_deploy=1", md_en)
        tg_zh = weekly.format_weekly_telegram(empty_groups, days=7, locale="zh", card_summary=summary)
        self.assertIn("审批卡 3 张", tg_zh)
        self.assertIn("即时RED 1", tg_zh)
        self.assertIn("汇总RED 1", tg_zh)
        self.assertIn("YELLOW升级 1", tg_zh)

        # Ordinary workflow edits mentioning "beyond trusted SHA/version pin bumps" classify as workflow_edit, not pin_bump.
        self.assertEqual(
            weekly.classify_card_reason("modifies workflow `.github/workflows/ci.yml` beyond trusted SHA/version pin bumps (non-uses line modified)"),
            "workflow_edit",
        )
        self.assertEqual(
            weekly.classify_card_reason("SHA-only pin bump of trusted action(s) in `.github/workflows/risk-gate.yml`"),
            "pin_bump",
        )


class MonthlyAuditTests(unittest.TestCase):
    def test_stratified_deterministic_sampling_prioritizes_yellow(self):
        items = [
            {"repo": "acme/app", "number": i, "tier": "GREEN", "auto_approved": True, "merged_at": f"2026-12-{i:02d}T00:00:00Z"}
            for i in range(1, 11)
        ] + [
            {"repo": "acme/app", "number": 100 + i, "tier": "YELLOW", "auto_approved": True, "merged_at": f"2026-12-{i:02d}T00:00:00Z"}
            for i in range(1, 4)
        ] + [
            {"repo": "acme/app", "number": 999, "tier": "RED", "auto_approved": False, "merged_at": "2026-12-01T00:00:00Z"},
        ]
        s1 = monthly.sample_auto_approved(items, sample_size=5, seed="2026-12")
        s2 = monthly.sample_auto_approved(items, sample_size=5, seed="2026-12")
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 5)
        self.assertEqual([x["number"] for x in s1[:3]], [101, 102, 103])
        self.assertNotIn(999, [x["number"] for x in s1])

    def test_multi_model_audit_reuses_quant_contract_and_respects_private_boundary(self):
        self.assertEqual(monthly.ARBITRATION_POLICY, "union_of_blockers_no_majority_override")
        models = monthly.resolve_audit_endpoints({
            "OPENAI_API_KEY": "k-openai",
            "ANTHROPIC_API_KEY": "k-anthropic",
            "GEMINI_API_KEY": "k-gemini",
            "OPENCODE_CROSS_REVIEW_MODEL": "opencode-go/gpt-6-luna",  # collides with openai -> deduplicated!
            "OPENCODE_API_KEY": "k-oc",
            "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
            "AGENTOPS_BRIEF_MODEL": "deepseek-flash",
            "AGENTOPS_BRIEF_API_KEY": "k-brief",
        })
        self.assertEqual([m["vendor"] for m in models], ["openai", "anthropic", "google", "deepseek"])

        clean_item = {"repo": "acme/app", "number": 21, "title": "Fix typo", "tier": "GREEN", "auto_approved": True, "private": False, "url": "https://github.com/acme/app/pull/21"}
        sneaky_item = {"repo": "acme/secret-repo", "number": 22, "title": "Minor tweak", "tier": "YELLOW", "auto_approved": True, "private": True, "url": "https://github.com/acme/secret-repo/pull/22"}
        ordinary_files = [{"filename": "src/helper.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+guard_bypass_flag = True  # disables order check\n"}]

        def fake_model(cfg, sys_p, evidence):
            if "acme/secret-repo#22" in evidence and cfg["vendor"] == "google":
                # Single-vendor quote-verified blocker MUST flag RED under union_of_blockers_no_majority_override,
                # even though openai, anthropic, and deepseek return clean!
                return {
                    "summary": "Found order guard bypass.",
                    "findings": [
                        {
                            "title": "Indirectly disables order guard",
                            "severity": "blocker",
                            "category": "inconsistency",
                            "evidence_quote": "+guard_bypass_flag = True  # disables order check",
                        },
                        {
                            "title": "Hallucinated quote must not block",
                            "severity": "blocker",
                            "category": "unsupported_claim",
                            "evidence_quote": "this line is nowhere in the diff excerpt",
                        },
                    ],
                }
            return {"summary": "No missed RED issues.", "findings": []}

        r1 = monthly.audit_pr_item(clean_item, ordinary_files, models, audit_model_fn=fake_model)
        r2 = monthly.audit_pr_item(sneaky_item, ordinary_files, models, audit_model_fn=fake_model)
        self.assertFalse(r1["flagged_should_be_red"])
        self.assertTrue(r2["flagged_should_be_red"])
        self.assertEqual(r2["arbitration_policy"], "union_of_blockers_no_majority_override")
        self.assertEqual(len(r2["consensus_report"]["blockers"]), 1)
        self.assertEqual(r2["consensus_report"]["unverified_count"], 1)
        self.assertTrue(any("google [blocker]" in f for f in r2["flags"]))

        md = monthly.summary_markdown(r2["consensus_report"])
        self.assertIn("union_of_blockers_no_majority_override", md)
        self.assertIn("Unverified quotes: 1", md)
        self.assertNotIn("Found order guard bypass.", md)  # raw prose omitted

        full_report = monthly.format_audit_report([r1, r2], total_auto_approved=10, models=models, include_private_details=True)
        self.assertIn("acme/secret-repo#22", full_report)
        public_report = monthly.format_audit_report([r1, r2], total_auto_approved=10, models=models, include_private_details=False)
        self.assertNotIn("acme/secret-repo", public_report)
        self.assertIn("1 private repository merge(s) flagged", public_report)

    def test_rule_classifier_flags_red_even_if_models_miss_it(self):
        item = {"repo": "acme/app", "number": 30, "title": "Update limits", "tier": "GREEN", "auto_approved": True, "private": False}
        funds_files = [{"filename": "src/trading/limits.py", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1,1 +1,1 @@\n-max_loss = 100\n+max_loss = 999\n"}]
        res = monthly.audit_pr_item(
            item, funds_files, [],
            audit_model_fn=lambda *_: {"summary": "missed", "findings": []},
        )
        self.assertTrue(res["flagged_should_be_red"])
        self.assertTrue(any("rule-classifier" in f for f in res["flags"]))

    def test_weekly_report_redacts_private_repos_marks_incomplete_and_emits_producer_meta(self):
        import urllib.error
        groups = weekly.group_entries([
            {
                "repo": "acme/public-app", "number": 1, "title": "Public fix",
                "url": "https://github.com/acme/public-app/pull/1", "merged_at": "2026-12-14T10:00:00Z",
                "tier": "GREEN", "auto_approved": True, "review_vendors": [], "private": False,
            },
            {
                "repo": "acme/secret-vault", "number": 9, "title": "Secret internal title",
                "url": "https://github.com/acme/secret-vault/pull/9", "merged_at": "2026-12-14T11:00:00Z",
                "tier": "RED", "auto_approved": False, "review_vendors": [], "private": True,
            },
        ])

        def flaky_pages(token, path, key=None):
            if path.startswith("/search/issues"):
                return [{"repository_url": "https://api.github.com/repos/acme/public-app", "number": 1}]
            raise urllib.error.HTTPError(path, 503, "unavailable", {}, None)

        cards, incomplete, failed_n = weekly.collect_weekly_card_events(
            ["acme"],
            token_fn=lambda _: "t",
            get_pages_fn=flaky_pages,
            return_status=True,
        )
        self.assertEqual(cards, [])
        self.assertTrue(incomplete)
        self.assertEqual(failed_n, 1)
        summary = weekly.summarize_decision_cards(cards, incomplete=incomplete, failed_fetches=failed_n)
        md = weekly.format_weekly_markdown(groups, card_summary=summary, redact_private=True)
        self.assertIn("INCOMPLETE REPORT", md)
        self.assertIn("acme/public-app#1", md)
        self.assertNotIn("acme/secret-vault", md)
        self.assertNotIn("Secret internal title", md)
        self.assertNotIn("secret-vault/pull/9", md)
        self.assertIn("Private repositories: 1 merged PR(s) (redacted)", md)

        # Producer writes urgency and categories into agentops-decision meta.
        al_loader = importlib.machinery.SourceFileLoader("agentops_autoland_109", str(ROOT / "bin" / "agentops-autoland"))
        al_spec = importlib.util.spec_from_loader(al_loader.name, al_loader)
        al_mod = importlib.util.module_from_spec(al_spec)
        al_loader.exec_module(al_mod)
        card = al_mod.Coordinator.format_decision_card(
            "boss",
            "changes governance code",
            context={
                "repo": "acme/public-app",
                "pr_number": 5,
                "head_sha": "a" * 40,
                "tier": "RED",
                "urgency": "daily_digest",
                "categories": ["governance_code"],
            },
        )
        meta = weekly.parse_decision_meta(card)
        self.assertEqual(meta.get("urgency"), "daily_digest")
        self.assertEqual(meta.get("categories"), ["governance_code"])


if __name__ == "__main__":
    unittest.main()
