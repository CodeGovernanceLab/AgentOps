"""Unit tests for gates/review_receipt.py and Coordinator review receipt handling."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

from gates.review_receipt import parse_review_receipt

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("autoland_receipt_mod", str(ROOT / "bin/agentops-autoland"))
SPEC = importlib.util.spec_from_loader("autoland_receipt_mod", LOADER)
AL = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(AL)

SHA = "a" * 40


class ParseReviewReceiptTests(unittest.TestCase):
    def test_parses_ai_review_receipt_v1(self):
        body = f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA}","status":"completed","unresolved_findings":false}}}} -->'
        parsed = parse_review_receipt(body)
        self.assertEqual(parsed["commit_sha"], SHA)
        self.assertEqual(parsed["status"], "completed")
        self.assertFalse(parsed["unresolved_findings"])

    def test_parses_codex_review_receipt_v1_with_default_completed_status(self):
        body = f'<!-- codex-review-receipt:v1 {{"review":{{"commit_sha":"{SHA}","unresolved_findings":false}}}} -->'
        parsed = parse_review_receipt(body)
        self.assertEqual(parsed["commit_sha"], SHA)
        self.assertEqual(parsed["status"], "completed")
        self.assertFalse(parsed["unresolved_findings"])

    def test_parses_codex_review_state_v1_alongside_security_marker(self):
        payload = {
            "code_review": {
                "commit_sha": SHA,
                "has_any_findings": False,
                "has_unresolved_findings": False,
                "status": "completed",
            },
            "security_review": {
                "commit_sha": SHA,
                "has_any_findings": None,
                "has_unresolved_findings": None,
                "status": "running",
            },
        }
        body = (
            "<!-- codex-pull-request-review-summary -->\n"
            f"<!-- codex-review-state:v1 {json.dumps(payload)} -->\n"
            f'<!-- codex-security-review:v1 {{"headSha":"{SHA}","status":"running"}} -->\n'
        )
        parsed = parse_review_receipt(body)
        self.assertEqual(parsed["commit_sha"], SHA)
        self.assertEqual(parsed["status"], "completed")
        self.assertIs(parsed["unresolved_findings"], False)

    def test_codex_review_state_completed_with_unknown_findings_fails_closed(self):
        payload = {"code_review": {"commit_sha": SHA, "status": "completed", "has_unresolved_findings": None}}
        body = f"<!-- codex-review-state:v1 {json.dumps(payload)} -->"
        self.assertIsNone(parse_review_receipt(body))

    def test_codex_review_state_running_stays_incomplete(self):
        payload = {"code_review": {"commit_sha": SHA, "status": "running", "has_unresolved_findings": None}}
        body = f"<!-- codex-review-state:v1 {json.dumps(payload)} -->"
        parsed = parse_review_receipt(body)
        self.assertEqual(parsed["status"], "running")

    def test_duplicate_markers_fail_closed(self):
        m = f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{SHA}","status":"completed"}}}} -->'
        self.assertIsNone(parse_review_receipt(f"{m}\n{m}"))


class CoordinatorCodexReceiptTests(unittest.TestCase):
    def _coord(self):
        return AL.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_REVIEWER_LOGINS": "reviewer-a[bot]",
            },
            dry=True,
        )

    def test_advisory_summary_and_findings_accept_codex_review_state_clean(self):
        coord = self._coord()
        body = (
            f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{SHA}",'
            '"has_any_findings":false,"has_unresolved_findings":false,"status":"completed"}} -->'
        )
        comments = [
            {
                "user": {"login": "reviewer-a[bot]", "type": "Bot"},
                "body": body,
                "updated_at": AL.iso(AL.now()),
            }
        ]
        pol = {"_review_age_hours": 24}
        self.assertEqual(coord.advisory_summary(None, "acme/app", 1, SHA, comments, pol), "0 条意见（建议性）")
        self.assertEqual(coord.findings(None, "acme/app", 1, SHA, "P1", comments=comments), [])

    def test_findings_fail_closed_on_codex_review_state_with_unresolved_findings(self):
        coord = self._coord()
        body = (
            f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{SHA}",'
            '"has_any_findings":true,"has_unresolved_findings":true,"status":"completed"}} -->'
        )
        comments = [
            {
                "user": {"login": "reviewer-a[bot]", "type": "Bot"},
                "body": body,
                "updated_at": AL.iso(AL.now()),
            }
        ]
        pol = {"_review_age_hours": 24}
        self.assertIn("1 条意见", coord.advisory_summary(None, "acme/app", 1, SHA, comments, pol))
        found = coord.findings(None, "acme/app", 1, SHA, "P1", comments=comments)
        self.assertEqual(len(found), 1)
        self.assertIn("unresolved findings", found[0])


if __name__ == "__main__":
    unittest.main()
