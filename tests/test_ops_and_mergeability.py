"""Unit tests for targeted ops dispatch, disable Telegram alerts, and mergeable_state retry."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("agentops_autoland_ops", str(ROOT / "bin/agentops-autoland"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
al = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(al)

REPO = "acme/app"
SHA = "a" * 40


def b64json(obj: dict) -> dict:
    return {"content": base64.b64encode(json.dumps(obj).encode()).decode()}


class FakeGitHub:
    def __init__(self, routes: dict):
        self.routes = dict(routes)
        self.writes = []

    def get(self, path: str):
        val = self.routes.get(path)
        if callable(val):
            return val()
        return val

    def pages(self, path: str, key=None):
        val = self.get(path)
        if val is None:
            return []
        return val.get(key, []) if key else val

    def call(self, method: str, path: str, body=None):
        self.writes.append((method, path, body))
        return self.routes.get((method, path), 200), {}


class OpsAndMergeabilityTests(unittest.TestCase):
    def test_targeted_ops_issue_dispatches_and_notifies_only_on_disable(self):
        def run_ops(label: str, wf: str, *, disable_status: int = 204, dry: bool = False):
            issue = {
                "number": 42,
                "state": "open",
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [{"name": label}],
                "body": f"agentops-workflow: {wf}\n",
                "html_url": f"https://github.com/{REPO}/issues/42",
            }
            pol = {"ops_dispatch": ["guard.yml"], "ops_toggle": ["heartbeat.yml"]}
            fake = FakeGitHub({
                f"/repos/{REPO}": {"default_branch": "main"},
                f"/repos/{REPO}/issues/42": issue,
                f"/repos/{REPO}/contents/.github/governance/autoland.json?ref=main": b64json(pol),
            })
            ci = FakeGitHub({
                ("PUT", f"/repos/{REPO}/actions/workflows/{wf}/disable"): disable_status,
                ("PUT", f"/repos/{REPO}/actions/workflows/{wf}/enable"): 204,
                ("POST", f"/repos/{REPO}/actions/workflows/{wf}/dispatches"): 204,
            })
            alerts: list[str] = []
            coord = al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_TELEGRAM_LOCALE": "zh"},
                token_fn=lambda role, _o: role,
                client=lambda tok: {"coordinator": fake, "ci": ci}[tok],
                dry=dry,
                out=lambda *_: None,
                notify_fn=lambda text: alerts.append(text) or True,
            )
            res = coord.targeted(REPO, "ops:42")
            return res, ci.writes, alerts

        res, ci_writes, alerts = run_ops("agentops:disable", "heartbeat.yml")
        self.assertEqual(len(res), 1)
        self.assertIn("disable heartbeat.yml", res[0])
        self.assertIn(("PUT", f"/repos/{REPO}/actions/workflows/heartbeat.yml/disable", None), ci_writes)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].splitlines(), [
            "⚠️ 工作流已停用 · app", "", "工作流：heartbeat.yml",
            "申请人：cgl-agent-builder（机器人） (#42)", f"https://github.com/{REPO}/issues/42",
        ])

        # Enable and run must NOT trigger disable alert.
        _, _, alerts_enable = run_ops("agentops:enable", "heartbeat.yml")
        self.assertEqual(alerts_enable, [])
        _, _, alerts_run = run_ops("agentops:run", "guard.yml")
        self.assertEqual(alerts_run, [])

        # Failed disable or dry-run must NOT trigger disable alert.
        _, _, alerts_fail = run_ops("agentops:disable", "heartbeat.yml", disable_status=500)
        self.assertEqual(alerts_fail, [])
        _, _, alerts_dry = run_ops("agentops:disable", "heartbeat.yml", dry=True)
        self.assertEqual(alerts_dry, [])

    def test_mergeable_state_unknown_retries_until_resolved(self):
        pr_states = [
            {
                "state": "open", "draft": False,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [], "base": {"ref": "main", "repo": {"default_branch": "main"}},
                "mergeable_state": "unknown",
                "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}},
            },
            {
                "state": "open", "draft": False,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [], "base": {"ref": "main", "repo": {"default_branch": "main"}},
                "mergeable_state": "clean",
                "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}},
            },
        ]
        calls = {"pr": 0}

        def next_pr():
            idx = min(calls["pr"], len(pr_states) - 1)
            calls["pr"] += 1
            return pr_states[idx]

        fake = FakeGitHub({
            f"/repos/{REPO}/pulls/7": next_pr,
            f"/repos/{REPO}/contents/.github/governance/autoland.json?ref=main": b64json({"ai_review_wait_minutes": 0}),
            f"/repos/{REPO}/issues/7/comments": [],
            f"/repos/{REPO}/commits/{SHA}/check-runs": {"check_runs": [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}]},
            f"/repos/{REPO}/commits/{SHA}/statuses": [{"context": "risk-gate", "state": "success", "description": "R1: cleared"}],
            f"/repos/{REPO}/pulls/7/commits": [{"sha": SHA, "author": {"login": "cgl-agent-builder[bot]"}, "commit": {"message": "feat: x"}}],
            f"/repos/{REPO}/pulls/7/files": [{"filename": "app.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+x = 1\n"}],
            f"/repos/{REPO}/pulls/7/reviews": [],
            ("PUT", f"/repos/{REPO}/pulls/7/merge"): 200,
        })
        sleeps: list[float] = []
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_MERGEABLE_RETRY_DELAYS": "1,2"},
            token_fn=lambda role, _o: role,
            client=lambda _tok: fake,
            out=lambda *_: None,
            sleep_fn=lambda d: sleeps.append(d),
        )
        res = coord.evaluate(REPO, 7)
        self.assertTrue(res.startswith("merged"), res)
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(calls["pr"], 2)

    def test_mergeable_state_unknown_exhausted_logs_and_waits(self):
        pr_unknown = {
            "state": "open", "draft": False,
            "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "labels": [], "base": {"ref": "main", "repo": {"default_branch": "main"}},
            "mergeable_state": "unknown",
            "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}},
        }
        fake = FakeGitHub({
            f"/repos/{REPO}/pulls/8": pr_unknown,
            f"/repos/{REPO}/issues/8/comments": [],
        })
        sleeps: list[float] = []
        logs: list[str] = []
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_MERGEABLE_RETRY_DELAYS": "1,2"},
            token_fn=lambda role, _o: role,
            client=lambda _tok: fake,
            out=lambda msg: logs.append(msg),
            sleep_fn=lambda d: sleeps.append(d),
        )
        res = coord.evaluate(REPO, 8)
        self.assertEqual(res, "wait")
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertTrue(any("mergeability unknown" in line for line in logs), logs)

    def test_mergeable_state_retry_skips_when_base_retargeted(self):
        pr_states = [
            {
                "state": "open", "draft": False,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [], "base": {"ref": "main", "repo": {"default_branch": "main"}},
                "mergeable_state": "unknown",
                "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}},
            },
            {
                "state": "open", "draft": False,
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [], "base": {"ref": "release", "repo": {"default_branch": "main"}},
                "mergeable_state": "clean",
                "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}},
            },
        ]
        calls = {"pr": 0}

        def next_pr():
            idx = min(calls["pr"], len(pr_states) - 1)
            calls["pr"] += 1
            return pr_states[idx]

        fake = FakeGitHub({f"/repos/{REPO}/pulls/9": next_pr})
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_MERGEABLE_RETRY_DELAYS": "1"},
            token_fn=lambda role, _o: role,
            client=lambda _tok: fake,
            out=lambda *_: None,
            sleep_fn=lambda _d: None,
        )
        self.assertEqual(coord.evaluate(REPO, 9), "skip")
        self.assertEqual(fake.writes, [])

    def test_private_repo_policy_overrides_precedence_and_caching(self):
        private_repo = "acme/private-records"
        fetches = {"count": 0}

        def fetch_overrides():
            fetches["count"] += 1
            return b64json({
                "ACME/App": {"ops_dispatch": ["cloud.yml"], "require_review": False},
                "acme/deploy-svc": {"merge_deploys": True},
            })

        fake = FakeGitHub({
            f"/repos/{private_repo}/contents/autoland/policy-overrides.json?ref=HEAD": fetch_overrides,
            f"/repos/{REPO}/contents/.github/governance/autoland.json?ref=main": b64json({"ops_dispatch": ["local.yml"]}),
        })
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_POLICY_OVERRIDES_REPO": private_repo,
                "AGENTOPS_POLICY_OVERRIDES": json.dumps({"acme/deploy-svc": {"enabled": False}}),
            },
            token_fn=lambda role, _o: role,
            client=lambda _tok: fake,
            out=lambda *_: None,
        )
        pol_app = coord.policy(fake, REPO, "main")
        pol_dep = coord.policy(fake, "acme/deploy-svc", "main")
        self.assertEqual(fetches["count"], 1)
        self.assertEqual(pol_app["ops_dispatch"], ["local.yml", "cloud.yml"])
        self.assertIs(pol_app["require_review"], False)
        self.assertTrue(pol_dep["merge_deploys"])
        self.assertFalse(pol_dep["enabled"])

    def test_private_repo_policy_overrides_fail_closed_without_leaking_repo_name(self):
        private_repo = "acme/secret-records-repo"
        # Missing / 404 file fails closed without printing repo name.
        fake_missing = FakeGitHub({})
        coord_missing = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_POLICY_OVERRIDES_REPO": private_repo},
            token_fn=lambda role, _o: role,
            client=lambda _tok: fake_missing,
            out=lambda *_: None,
        )
        with self.assertRaises(SystemExit) as ctx:
            coord_missing.policy(fake_missing, REPO, "main")
        self.assertNotIn(private_repo, str(ctx.exception))

        # Exact identical AND case-insensitive duplicate repo keys fail closed during decode.
        for raw_dup in (
            '{"acme/app":{"merge_deploys":true},"acme/app":{"merge_deploys":false}}',
            '{"Acme/App":{"merge_deploys":true},"acme/app":{"merge_deploys":false}}',
        ):
            fake_dup = FakeGitHub({
                f"/repos/{private_repo}/contents/autoland/policy-overrides.json?ref=HEAD": {
                    "content": base64.b64encode(raw_dup.encode()).decode(),
                },
            })
            coord_dup = al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_POLICY_OVERRIDES_REPO": private_repo},
                token_fn=lambda role, _o: role,
                client=lambda _tok: fake_dup,
                out=lambda *_: None,
            )
            with self.assertRaises(SystemExit) as ctx_dup:
                coord_dup.policy(fake_dup, REPO, "main")
            self.assertIn("duplicate", str(ctx_dup.exception))
            self.assertNotIn(private_repo, str(ctx_dup.exception))

        # Missing coordinator token fails closed.
        coord_notok = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_POLICY_OVERRIDES_REPO": private_repo},
            token_fn=lambda _role, _o: None,
            client=lambda _tok: fake_missing,
            out=lambda *_: None,
        )
        with self.assertRaises(SystemExit) as ctx_notok:
            coord_notok.policy(fake_missing, REPO, "main")
        self.assertNotIn(private_repo, str(ctx_notok.exception))

        # Invalid format rejected at init without printing repo name.
        with self.assertRaises(SystemExit) as ctx_bad:
            al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_POLICY_OVERRIDES_REPO": "secret-not-a-repo"},
                token_fn=lambda role, _o: role,
                client=lambda _tok: fake_missing,
                out=lambda *_: None,
            )
        self.assertNotIn("secret-not-a-repo", str(ctx_bad.exception))


if __name__ == "__main__":
    unittest.main()
