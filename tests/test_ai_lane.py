"""The AI approval lane trial records decisions and never influences a merge."""
import io
import json
import unittest
from unittest import mock

from gates import ai_lane
from test_autoland import REPO, SHA, al, ok_run, pr, receipt, risk_ok, routes, run


def verdict(vendor, state="approve", **extra):
    return {"reviewer": f"{vendor}-bot", "vendor": vendor, "state": state, "reason": "", **extra}


def info(*categories, reasons=(), uncertain=False):
    return {"tier": "RED", "categories": list(categories), "reasons": list(reasons), "uncertain": uncertain}


FILES = [{"filename": ".github/workflows/docs.yml", "patch": "+x"}]


class AiLaneTests(unittest.TestCase):
    def record(self, tier_info, receipts=(), second=None, files=FILES, funds=False, previous=None):
        calls = []

        def second_fn():
            calls.append(1)
            return second

        out = ai_lane.trial_record(previous, sha=SHA, tier_info=tier_info, pr_files=files, funds_repo=funds,
                                   receipts=list(receipts), second_review_fn=second_fn)
        return out, len(calls)

    def test_reserved_changes_stay_with_the_owner_and_cost_nothing(self):
        cases = [
            (info("money_trading"), FILES, False),
            (info("workflow_edit", "secrets_iam"), FILES, False),
            (info("rule_loosening"), FILES, False),
            (info("a_category_added_later"), FILES, False),
            (info("workflow_edit", uncertain=True), FILES, False),
            (info(), FILES, False),
            (info("production_deploy"), FILES, True),
            (info("workflow_edit", reasons=["adds privileged workflow `x` (write scope)"]), FILES, False),
            (info("coordinator_self"), [{"filename": "gates/notification_tier.py"}], False),
            (info("governance_code"), [{"filename": "docs/a.md", "previous_filename": "pr-governance/a.md"}], False),
        ]
        for tier_info, files, funds in cases:
            out, calls = self.record(tier_info, [verdict("openai")], verdict("anthropic"), files, funds)
            self.assertEqual((out["decision"], calls), ("human", 0), tier_info)

    def test_two_vendors_decide_the_rest(self):
        lane = info("workflow_edit")
        self.assertEqual(self.record(lane, [verdict("openai")], verdict("anthropic"))[0]["decision"], "would_merge")
        blocked, calls = self.record(lane, [verdict("openai", "block")], verdict("anthropic"))
        self.assertEqual((blocked["decision"], calls), ("would_block", 0))
        self.assertEqual(self.record(lane, [verdict("openai")], verdict("anthropic", "block"))[0]["decision"], "would_block")
        self.assertEqual(
            self.record(lane, [verdict("openai")], verdict("anthropic", should_be_red=True))[0]["decision"], "would_block")
        self.assertEqual(self.record(lane, [verdict("openai")], verdict("openai"))[0]["decision"], "no_second_review")
        self.assertEqual(self.record(lane, [], verdict("anthropic")), ({"head": SHA[:12], "decision": "no_receipt", "why": ""}, 0))
        self.assertEqual(self.record(lane, [verdict("openai")], None)[0]["decision"], "paused")

    def test_a_final_record_is_reused_for_the_same_head_only(self):
        done = {"head": SHA[:12], "decision": "would_merge", "why": ""}
        self.assertEqual(self.record(info("workflow_edit"), [verdict("openai")], verdict("anthropic"), previous=done), (done, 0))
        for stale in ({**done, "head": "b" * 12}, {**done, "decision": "paused"}):
            self.assertEqual(self.record(info("workflow_edit"), [verdict("openai")], verdict("anthropic"), previous=stale)[1], 1)

    def test_budget_reserve_protects_real_reviews(self):
        cfg = {"AI_GATEWAY_URL": "https://gw.example", "AI_GATEWAY_TOKEN": "t"}
        quota = lambda usd, ok=True: lambda req, timeout: io.BytesIO(
            json.dumps({"monthly_budget_remaining_usd": usd, "sufficient": ok}).encode())
        self.assertEqual(ai_lane.remaining_budget_usd(cfg, opener=quota(12.5)), 12.5)
        self.assertEqual(ai_lane.remaining_budget_usd(cfg, opener=quota(12.5, ok=False)), 0.0)
        self.assertEqual(ai_lane.remaining_budget_usd({}, opener=quota(12.5)), 0.0)
        review = lambda *a: self.fail("must not call a model")
        self.assertIsNone(ai_lane.second_review(cfg, repo=REPO, n=1, tier_info=info("workflow_edit"), pr_files=FILES,
                                                redact_fn=None, budget_fn=lambda cfg: 5.0, review_fn=review))

    def test_autoland_outcome_is_the_same_with_any_trial_result(self):
        files = {f"/repos/{REPO}/pulls/1/files": [
            {"filename": ".github/workflows/x.yml", "status": "modified", "patch": "-a\n+b", "additions": 1, "deletions": 1}]}
        results = []
        for effect in (lambda *a, **k: {"head": SHA[:12], "decision": "would_merge", "why": ""}, RuntimeError("down")):
            with mock.patch.object(al.ai_lane, "trial_record", side_effect=effect) as trial:
                _, fake, res = run(routes(pr(), [ok_run], [risk_ok], comments=[receipt()], extra=files))
            self.assertTrue(trial.called)
            self.assertIn("needs human (RED)", res)
            self.assertFalse(any(path.endswith(("/merge", "/labels")) and "approved" in json.dumps(body or {})
                                 for _, path, body in fake.writes))
            results.append(res)
        self.assertEqual(results[0], results[1])

    def test_report_line_counts_decisions(self):
        decisions = ("would_merge", "would_merge", "would_block", "human", "paused")
        groups = {"OWNER_APPROVED": [{"ai_lane": ai_lane.lane_decision({"ai_lane": {"decision": d}})} for d in decisions],
                  "GREEN": [{"ai_lane": ai_lane.lane_decision({})}]}
        self.assertIn("would merge 2, would block 1, Owner only 1, undecided 1", ai_lane.trial_lines(groups, zh=False)[0])
        self.assertIn("会放行 2", ai_lane.trial_lines(groups, zh=True)[0])
        self.assertEqual(ai_lane.trial_lines({"GREEN": groups["GREEN"]}, zh=True), [])
        self.assertEqual(ai_lane.trial_suffix(groups["OWNER_APPROVED"][0]), " — AI: would_merge")

if __name__ == "__main__":
    unittest.main()
