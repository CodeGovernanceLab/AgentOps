"""Autofix must not spend a pull request's attempts while the AI supply is down."""
import json
import os
import subprocess
import unittest
from unittest import mock
from pathlib import Path

from gates import fix_runner_supply as supply
from test_fix_worker import REPO, FakeGitHub, fw, make_pr


class FixRunnerSupplyTests(unittest.TestCase):
    def setUp(self):
        # tests/run.sh exports AGENTOPS_DRY_RUN=1, and a dry run skips the probe.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENTOPS_DRY_RUN", None)
        os.environ.pop("GITHUB_EVENT_NAME", None)

    def test_gateway_outage_releases_claim_and_stops_without_failing(self):
        gh = FakeGitHub({
            f"/repos/{REPO}/pulls/7": make_pr(),
            f"/repos/{REPO}/issues/7/comments": [],
        })
        w = fw.FixWorker(
            {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_FIX_RUNNER": "opencode run"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: gh,
            out=lambda *_: None,
            err_out=lambda *_: None,
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr='Error: Bad Gateway: {"error":{"type":"upstream_unavailable"}}'),
        )
        with mock.patch.object(fw.FixWorker, "_prepare_worktree", return_value=(Path("/tmp/m"), Path("/tmp/w"))):
            with mock.patch.object(fw.FixWorker, "_cleanup_worktree"):
                res = w.run_once(repo=REPO, pr_num=7, max_prs=1)
        self.assertEqual(res[0][0], "upstream_unavailable")
        self.assertTrue(any(m == "DELETE" and "/issues/comments/" in p for m, p, _ in gh.writes))
        self.assertEqual(gh.extra_comments, [])
        with mock.patch.object(supply, "gateway_unavailable_reason", return_value=""):
            with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
                with mock.patch.object(fw.FixWorker, "run_once", return_value=res):
                    self.assertEqual(fw.main([]), 0)

    def test_gateway_preflight_blocks_claims_until_upstream_recovers(self):
        import io
        import urllib.error
        env = {"AI_GATEWAY_URL": "https://gw.example/", "AI_GATEWAY_TOKEN": "t"}
        seen = []

        def down(req, timeout):
            seen.append(req.full_url)
            self.assertEqual([m["role"] for m in json.loads(req.data)["messages"]], ["user", "assistant", "tool"])
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"{}"))

        self.assertEqual(supply.gateway_unavailable_reason(env, opener=down), "HTTP 502")
        self.assertEqual(seen, ["https://gw.example/v1/chat/completions"])
        self.assertEqual(supply.gateway_unavailable_reason(env, opener=lambda req, timeout: io.BytesIO(b"{}")), "")
        # Direct-vendor and local runners configure no gateway and are not probed.
        self.assertEqual(supply.gateway_unavailable_reason({}, opener=down), "")
        # Gateway URL configured without token fails closed so no PR is claimed without credentials.
        self.assertEqual(
            supply.gateway_unavailable_reason({"AI_GATEWAY_URL": "https://gw.example/"}, opener=down),
            "missing AI_GATEWAY_TOKEN",
        )
        msg, needs_attention = supply.paused_notice({"AI_GATEWAY_URL": "https://gw.example/", "AI_GATEWAY_TOKEN": ""})
        self.assertIn("missing AI_GATEWAY_TOKEN", msg)
        self.assertTrue(needs_attention)
        with mock.patch.object(supply, "gateway_unavailable_reason", return_value="HTTP 502"):
            with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
                with mock.patch.object(fw.FixWorker, "run_once", side_effect=AssertionError("must not claim")):
                    self.assertEqual(fw.main([]), 0)
                    # The scheduled poll turns red so the router alerts, at most once a day.
                    with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}):
                        self.assertEqual(fw.main([]), 1)

    def test_used_up_quota_is_a_quiet_pause_but_other_refusals_are_not(self):
        import io
        import urllib.error
        env = {"AI_GATEWAY_URL": "https://gw.example/", "AI_GATEWAY_TOKEN": "t", "GITHUB_EVENT_NAME": "schedule"}

        def reason(body):
            def refuse(req, timeout):
                raise urllib.error.HTTPError(req.full_url, 503, "", {}, io.BytesIO(body))
            return supply.gateway_unavailable_reason(env, opener=refuse)

        def attempts(*reasons):
            return json.dumps({"error": {"type": "x", "attempts": [{"status": 429, "reason": r} for r in reasons]}}).encode()

        self.assertEqual(reason(attempts("quota")), supply.QUOTA_REASON)
        for body in (attempts("quota", "session"), attempts("other"), attempts(), b"[]", b"{}", b"not json"):
            self.assertEqual(reason(body), "HTTP 503")
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(fw.al, "load_config", return_value={"AGENTOPS_AGENT": "codex@host"}):
                with mock.patch.object(fw.FixWorker, "run_once", side_effect=AssertionError("must not claim")):
                    for why, code in ((supply.QUOTA_REASON, 0), ("HTTP 502", 1)):
                        with mock.patch.object(supply, "gateway_unavailable_reason", return_value=why):
                            self.assertEqual(fw.main([]), code)

    def test_only_a_permission_denial_turns_a_failed_claim_into_a_skip(self):
        for status, expected in ((403, "skipped"), (500, "error")):
            gh = FakeGitHub({f"/repos/{REPO}/pulls/7": make_pr(), f"/repos/{REPO}/issues/7/comments": []}, claim_status=status)
            w = fw.FixWorker(
                {"AGENTOPS_AGENT": "codex@workstation", "AGENTOPS_FIX_RUNNER": "true"},
                token_fn=lambda r, o: "tok", client=lambda tok: gh, out=lambda *_: None, err_out=lambda *_: None,
            )
            self.assertEqual(w.process_pr(REPO, 7)[0], expected)


if __name__ == "__main__":
    unittest.main()
