"""Offline tests for bin/agentops-tasks classification."""
import importlib.machinery
import importlib.util
import json
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("tasks", str(ROOT / "bin/agentops-tasks"))
spec = importlib.util.spec_from_loader("tasks", loader)
tasks = importlib.util.module_from_spec(spec)
loader.exec_module(tasks)
al = tasks.al


def comment(login, body):
    return {"user": {"login": login, "type": "Bot"}, "body": body}


def state(lease):
    return comment("cgl-agent-coordinator[bot]", f"{al.STATE_MARK}{json.dumps({'lease_until': lease})} -->\nx")


def claim(agent, until):
    return comment("cgl-agent-builder[bot]", f"{tasks.CLAIM_MARK}{json.dumps({'agent': agent, 'until': until})} -->\nx")


FUTURE = al.iso(al.now() + timedelta(hours=2))
PAST = al.iso(al.now() - timedelta(hours=2))
B, C = "cgl-agent-builder", "cgl-agent-coordinator"


class TaskTests(unittest.TestCase):
    def test_owner_agent_sees_its_pr(self):
        item = {"body": "Agent: cursor@laptop\n..."}
        self.assertEqual(tasks.classify("cursor@laptop", item, [state(FUTURE)], B, C)[0], "mine")

    def test_others_wait_for_the_lease(self):
        item = {"body": "Agent: cursor@laptop"}
        self.assertTrue(tasks.classify("dsh@mini", item, [state(FUTURE)], B, C)[0].startswith("reserved"))
        self.assertEqual(tasks.classify("dsh@mini", item, [state(PAST)], B, C)[0], "claimable")

    def test_active_claim_wins_expired_claim_does_not(self):
        item = {"body": "Agent: cursor@laptop"}
        self.assertEqual(tasks.classify("dsh@mini", item, [state(PAST), claim("codex@vps", FUTURE)], B, C)[0], "claimed by codex@vps")
        self.assertEqual(tasks.classify("dsh@mini", item, [state(PAST), claim("codex@vps", PAST)], B, C)[0], "claimable")

    def test_claims_by_non_builder_accounts_are_ignored(self):
        item = {"body": "Agent: cursor@laptop"}
        fake = {"user": {"login": "cgl-agent-builder[bot]", "type": "User"},
                "body": f"{tasks.CLAIM_MARK}{json.dumps({'agent': 'evil@x', 'until': FUTURE})} -->"}
        self.assertEqual(tasks.classify("dsh@mini", item, [state(PAST), fake], B, C)[0], "claimable")

    def test_pr_without_owner_is_claimable(self):
        self.assertEqual(tasks.classify("dsh@mini", {"body": ""}, [], B, C)[0], "claimable")

    def test_autofix_bot_claims_are_recognized_by_dual_identity_claim_bots(self):
        bots = tasks.claim_bots_from_config({
            "AGENTOPS_BUILDER_LOGIN": "cgl-agent-builder[bot]",
            "AGENTOPS_AUTOFIX_LOGIN": "agentops-autofix[bot]",
        })
        self.assertEqual(bots, ("cgl-agent-builder", "agentops-autofix"))
        autofix_claim = comment(
            "agentops-autofix[bot]",
            f"{tasks.CLAIM_MARK}{json.dumps({'agent': 'actions-autofix@github', 'until': FUTURE})} -->\nclaimed",
        )
        item = {"body": "Agent: antigravity@laptop"}
        self.assertEqual(
            tasks.classify("dsh@mini", item, [state(PAST), autofix_claim], bots, C)[0],
            "claimed by actions-autofix@github",
        )


if __name__ == "__main__":
    unittest.main()
