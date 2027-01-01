"""Offline unit tests for bin/agentops-weekly-report and bin/agentops-monthly-audit."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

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
            "user": {"login": "agentops-coordinator[bot]", "type": "Bot"},
            "body": '<!-- agentops-state {"auto_approved":true,"merged":"' + "a" * 40 + '","tier":"YELLOW"} -->\n**Autoland:** merged',
        }
        st = weekly.parse_coordinator_state([coord_comment], "agentops-coordinator")
        self.assertEqual(st["tier"], "YELLOW")

        pr_green = {
            "repo": "acme/app", "number": 11, "title": "Bump requests", "html_url": "https://github.com/acme/app/pull/11",
            "merged_at": "2026-12-10T10:00:00Z", "labels": [], "merged_by": {"login": "agentops-coordinator[bot]"},
        }
        pr_yellow = {
            "repo": "acme/app", "number": 12, "title": "Pin PrGovernance", "html_url": "https://github.com/acme/app/pull/12",
            "merged_at": "2026-12-11T10:00:00Z", "labels": [], "merged_by": {"login": "agentops-coordinator[bot]"},
        }
        pr_red = {
            "repo": "acme/app", "number": 13, "title": "Update deploy", "html_url": "https://github.com/acme/app/pull/13",
            "merged_at": "2026-12-12T10:00:00Z", "labels": [{"name": "owner-approved"}], "merged_by": {"login": "agentops-coordinator[bot]"},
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
        self.assertIn("YELLOW auto-merged: 1", md)
        tg = weekly.format_weekly_telegram(groups, days=7, locale="zh")
        self.assertEqual(tg.splitlines()[:7], [
            "📊 合并周报", "过去 7 天共合并 3 个 PR。", "",
            "自动合并：1 个", "中风险自动合并：1 个", "人工批准：1 个", "· app #11 Bump requests",
        ])
        self.assertIn("· app #12 🟡 Pin PrGovernance", tg)
        self.assertEqual(weekly.format_weekly_markdown({"GREEN": [], "YELLOW_AUTO": [], "OWNER_APPROVED": []}), "")

    def test_weekly_list_limit_is_shared_between_tiers(self):
        items = [{"repo": "org/app", "number": i, "tier": "GREEN" if i < 6 else "YELLOW", "auto_approved": True,
                  "title": "Update\nsettings abcdef12 https://example.org"} for i in range(10)]
        for locale, more in [("zh", "另 2 个"), ("en", "+2 more")]:
            text = weekly.format_weekly_telegram(weekly.group_entries(items), locale=locale)
            self.assertEqual(text.count("\n· "), 8)
            self.assertEqual(text.splitlines()[-1], more)
            self.assertIn("· app #0 Update settings\n", text)
            self.assertNotRegex(text, r"org/|abcdef12|https:")


class MonthlyAuditTests(unittest.TestCase):
    def test_telegram_shows_tier_and_findings_without_internal_tags(self):
        items = [{"repo": "org/tools", "number": i, "tier": "YELLOW",
                  "flags": ["rule-classifier: changes owner paths: policy.json", "review [blocker]: 缺少校验"]} for i in range(9)]
        text = monthly.format_audit_telegram(items, "zh")
        self.assertIn("\n· tools #0 原为中风险 · 修改了受保护文件 / 缺少校验\n", text)
        self.assertEqual(text.count("\n· "), 8)
        self.assertIn("\n另 1 个\n下一步：", text)
        self.assertNotRegex(text, r"org/|\[|rule-classifier")
        self.assertIn("\n+1 more\nNext step: ", monthly.format_audit_telegram(items, "en"))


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

    def test_resolve_audit_endpoints_prefers_central_gateway(self):
        models = monthly.resolve_audit_endpoints({
            "AI_GATEWAY_URL": "https://gateway.example.test",
            "AI_GATEWAY_TOKEN": "tok-oidc",
        })
        self.assertEqual([m["slot"] for m in models], ["gateway.flagship_audit", "gateway.flagship_second"])
        self.assertEqual([m["vendor"] for m in models], ["openai", "anthropic"])
        self.assertEqual([m["model"] for m in models], ["flagship_audit", "flagship_second"])
        self.assertTrue(all(m["api_url"] == "https://gateway.example.test/v1/chat/completions" for m in models))

    def test_gateway_votes_are_counted_per_vendor(self):
        models = monthly.resolve_audit_endpoints({"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "t"})
        item = {"repo": "acme/app", "number": 1, "title": "Fix typo", "tier": "GREEN"}
        files = [{"filename": "README.md", "status": "modified", "patch": "+x"}]
        clean = json.dumps({"summary": "ok", "findings": []})

        def answer(url, key, model, *args, **kwargs):
            self.assertEqual(kwargs.get("response_format"), monthly.GATEWAY_RESPONSE_FORMAT)
            if model == "flagship_second" and second_down:
                raise TimeoutError
            return clean, model, ""  # the gateway reports the scenario name

        for second_down, mode, errors in ((False, "dual_ai", 0), (True, "single_ai", 1)):
            with mock.patch.object(monthly, "_call_model_http_with_meta", side_effect=answer):
                result = monthly.audit_pr_item(item, files, models)
            self.assertEqual(result["consensus_report"]["audit_mode"], mode)
            self.assertEqual(len(result["audit_errors"]), errors)

    def test_central_timer_change_is_judged_like_at_the_merge(self):
        path = "autoland/policy-overrides.json"
        job = {"cron": "15 12 * * *"}
        watch = {"probe.yml": {"max_age_days": {"": 2}}}
        full, no_timer = {"timers": {"probe.yml": job}, "run_watch": watch}, {"run_watch": watch}
        item = {"repo": "acme/records", "number": 5, "title": "Timers", "tier": "YELLOW", "private": True}
        env = {"AGENTOPS_POLICY_OVERRIDES_REPO": "Acme/Records", "AGENTOPS_POLICY_OVERRIDES_PATH": path}

        def flagged(old, new, settings):
            files = [{"filename": path, "status": "modified", "additions": 1, "deletions": 1, "changes": 2,
                      "patch": "@@ -1 +1 @@\n-old\n+new"}]
            texts = [{path: json.dumps({"acme/app": side})} for side in (old, new)]
            with mock.patch.dict("os.environ", settings, clear=False):
                return monthly.audit_pr_item(
                    item, files, [], pol={"owner_paths": [path]}, base_contents=texts[0], head_contents=texts[1],
                )["flagged_should_be_red"]

        self.assertFalse(flagged(full, no_timer, env))
        self.assertFalse(flagged({}, full, env))
        self.assertTrue(flagged(full, {"timers": {"probe.yml": job}}, env))
        self.assertTrue(flagged(full, no_timer, {"AGENTOPS_POLICY_OVERRIDES_REPO": "acme/other"}))

    def test_gateway_http_call_passes_schema_and_reads_gateway_metadata(self):
        import io
        from gates.cross_vendor_review import _call_model_http_with_meta

        seen_bodies = []

        class FakeResp(io.BytesIO):
            def __init__(self, payload: bytes, headers: dict):
                super().__init__(payload)
                self.status = 200
                self.headers = headers

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_urlopen(req, timeout=0):
            seen_bodies.append(json.loads(req.data.decode("utf-8")))
            if len(seen_bodies) == 1:
                body = json.dumps({
                    "model": "flagship_audit",
                    "gateway": {"model": "gpt-5.4", "vendor": "openai"},
                    "choices": [{"message": {"content": '{"summary":"ok","findings":[]}'}}],
                }).encode("utf-8")
                return FakeResp(body, {})
            body = json.dumps({
                "model": "flagship_second",
                "choices": [{"message": {"content": '{"summary":"ok","findings":[]}'}}],
            }).encode("utf-8")
            return FakeResp(body, {"X-Gateway-Model": "claude-opus-4-6", "X-Gateway-Vendor": "anthropic"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            text1, model1, vendor1 = _call_model_http_with_meta(
                "https://gw.example.test/v1/chat/completions", "tok", "flagship_audit",
                "sys", "user", response_format=monthly.GATEWAY_RESPONSE_FORMAT,
            )
            text2, model2, vendor2 = _call_model_http_with_meta(
                "https://gw.example.test/v1/chat/completions", "tok", "flagship_second",
                "sys", "user", response_format=monthly.GATEWAY_RESPONSE_FORMAT,
            )
        self.assertEqual((model1, vendor1), ("gpt-5.4", "openai"))
        self.assertEqual((model2, vendor2), ("claude-opus-4-6", "anthropic"))
        self.assertIn("summary", text1)
        self.assertIn("summary", text2)
        self.assertEqual(seen_bodies[0]["response_format"], monthly.GATEWAY_RESPONSE_FORMAT)

    def test_multi_model_audit_respects_private_boundary_and_ignores_legacy_brief_fallback(self):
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
        self.assertEqual([m["vendor"] for m in models], ["openai", "anthropic", "google"])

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

    def test_monthly_audit_activity_pagination_follows_cursor_and_fails_closed(self):
        from unittest import mock

        item = {"repo": "acme/app", "_pr": {"head": {"ref": "feat/funds-test"}}}
        calls = []

        def fake_gh(token, method, url, body=None):
            calls.append(url)
            if "after=p2" in url:
                return 200, [{"id": 2}], ""
            return 200, [{"id": 1}], '<https://api.github.com/repos/acme/app/activity?ref=feat/funds-test&after=p2>; rel="next"'

        with mock.patch.object(monthly, "gh_call_with_link", side_effect=fake_gh):
            got = monthly._fetch_pr_push_activity("tok", item, max_pages=5)
        self.assertEqual(got, [{"id": 1}, {"id": 2}])
        self.assertEqual(len(calls), 2)

        def fake_cap(token, method, url, body=None):
            return 200, [{"id": 1}], '<https://api.github.com/repos/acme/app/activity?ref=feat/funds-test&after=more>; rel="next"'

        with mock.patch.object(monthly, "gh_call_with_link", side_effect=fake_cap):
            self.assertIsNone(monthly._fetch_pr_push_activity("tok", item, max_pages=1))


if __name__ == "__main__":
    unittest.main()
