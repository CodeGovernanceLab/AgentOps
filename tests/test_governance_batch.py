"""Tests for combined governance PR batch summary (D3)."""
from __future__ import annotations

import unittest

from gates.governance_batch import build_governance_batch_messages, governance_batch_fingerprint


class GovernanceBatchSummaryTests(unittest.TestCase):
    def test_combines_governance_prs_into_one_summary_message_with_links(self) -> None:
        items = [
            {
                "repo": "CodeGovernanceLab/AgentOps",
                "number": 112,
                "title": "fix(autoland): skip wait_ai on owner-approved and harden claims",
                "head_sha": "903eeb5" + "0" * 33,
                "tier": "RED",
            },
            {
                "repo": "CodeGovernanceLab/PrGovernance",
                "number": 117,
                "title": "feat(train): weekly batched release train",
                "head_sha": "c82a978" + "0" * 33,
                "tier": "RED",
            },
        ]
        msgs = build_governance_batch_messages(items, batch_title="Governance Upgrade Batch")
        self.assertEqual(len(msgs), 1)
        text = msgs[0]["text"]
        self.assertIn("2 PR(s)", text)
        self.assertIn("https://github.com/CodeGovernanceLab/AgentOps/pull/112", text)
        self.assertIn("https://github.com/CodeGovernanceLab/PrGovernance/pull/117", text)
        kb = msgs[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(kb), 2)
        self.assertEqual(kb[0][0]["url"], "https://github.com/CodeGovernanceLab/AgentOps/pull/112")
        self.assertEqual(msgs[0]["fingerprint"], governance_batch_fingerprint(list(reversed(items))))

    def test_large_batch_chunks_under_telegram_limit(self) -> None:
        items = [
            {
                "repo": "CodeGovernanceLab/AgentOps",
                "number": 200 + i,
                "title": f"chore(governance): batched upgrade item #{i} with detailed summary text",
                "head_sha": f"{i:040x}",
                "tier": "RED",
            }
            for i in range(35)
        ]
        msgs = build_governance_batch_messages(items, max_chars=3800)
        self.assertGreater(len(msgs), 1)
        total_items = 0
        for m in msgs:
            self.assertLessEqual(len(m["text"]), 3800)
            self.assertEqual(len(m["reply_markup"]["inline_keyboard"]), m["item_count"])
            total_items += m["item_count"]
        self.assertEqual(total_items, 35)


if __name__ == "__main__":
    unittest.main()
