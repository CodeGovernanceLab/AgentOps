"""Offline tests for bin/agentops-autoland (no network, no credentials)."""
import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("autoland", str(ROOT / "bin/agentops-autoland"))
spec = importlib.util.spec_from_loader("autoland", loader)
al = importlib.util.module_from_spec(spec)
loader.exec_module(al)

SHA = "a" * 40
REPO = "acme/app"


def b64(obj):
    raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
    return {"content": base64.b64encode(raw).decode()}


class Fake:
    """Minimal GitHub double: GET responses by path (query ignored), writes recorded."""

    def __init__(self, routes, token="t"):
        self.routes, self.token, self.writes = routes, token, []

    def _get(self, path):
        return self.routes.get(path.split("?")[0])

    def call(self, method, path, body=None, accept=None):
        if method == "GET":
            data = self._get(path)
            return (200, data) if data is not None else (404, None)
        self.writes.append((method, path.split("?")[0], body))
        if path.endswith("/merge"):
            return self.routes.get("merge_status", 200), {"sha": "b" * 40}
        return 200, None

    def get(self, path):
        return self._get(path)

    def pages(self, path, key=None):
        data = self._get(path) or ({key: []} if key else [])
        return data.get(key, []) if key else data


def pr(**kw):
    base = {"state": "open", "draft": False, "user": {"login": "cgl-agent-builder[bot]"},
            "labels": [], "base": {"ref": "main"}, "mergeable_state": "blocked",
            "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}}}
    base.update(kw)
    return base


def routes(pull, runs=(), statuses=(), comments=(), policy=None, private=False, extra=None):
    r = {f"/repos/{REPO}/pulls/1": pull,
         f"/repos/{REPO}/commits/{SHA}/check-runs": {"check_runs": list(runs)},
         f"/repos/{REPO}/commits/{SHA}/status": {"statuses": list(statuses)},
         f"/repos/{REPO}/issues/1/comments": list(comments)}
    if policy is not None:
        r[f"/repos/{REPO}/contents/{'governance' if private else '.github/governance'}/policy.json"] = b64(policy)
    r.update(extra or {})
    return r


def run(r, cfg=None, ci=None):
    fake = Fake(r)
    fakes = {"coordinator": fake, "ci": ci}
    out = []
    c = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **(cfg or {})},
                       token_fn=lambda role, owner: role if fakes.get(role) else None,
                       client=lambda tok: fakes[tok], out=out.append)
    return c, fake, c.evaluate(REPO, 1)


ok_run = {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}
bad_run = {"id": 2, "name": "test", "status": "completed", "conclusion": "failure", "output": {"title": "assert 1 == 2"}}
ai_ok = {"context": "ai-review", "state": "success", "description": "Reviewer evidence covers this head"}
risk_ok = {"context": "risk-gate", "state": "success", "description": "R1: review verified"}


class AutolandTests(unittest.TestCase):
    def test_merges_green_public_pr_pinned_to_head(self):
        _, fake, res = run(routes(pr(), [ok_run], [ai_ok, risk_ok]))
        self.assertTrue(res.startswith("merged"))
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": SHA}), fake.writes)
        self.assertIn(("DELETE", f"/repos/{REPO}/git/refs/heads/feat/x", None), fake.writes)

    def test_builder_login_formats_and_other_authors(self):
        for login in ("app/cgl-agent-builder", "cgl-agent-builder[bot]"):
            _, _, res = run(routes(pr(user={"login": login}), [ok_run], [ai_ok, risk_ok]))
            self.assertTrue(res.startswith("merged"), login)
        _, fake, res = run(routes(pr(user={"login": "someone"}), [ok_run], [ai_ok]))
        self.assertEqual(res, "skip")
        self.assertEqual(fake.writes, [])

    def test_hold_and_foreign_owner(self):
        _, fake, res = run(routes(pr(labels=[{"name": "do-not-merge/hold"}]), [ok_run], [ai_ok]))
        self.assertEqual(res, "hold")
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        self.assertIn("skipped", c.evaluate("other/repo", 1))

    def test_waits_while_checks_or_review_pending(self):
        pending = dict(ok_run, status="in_progress", conclusion=None)
        self.assertEqual(run(routes(pr(), [pending], [ai_ok]))[2], "wait")
        self.assertEqual(run(routes(pr(), [ok_run], [dict(ai_ok, state="pending")]))[2], "wait")

    def test_failure_asks_author_then_escalates_without_progress(self):
        c, fake, res = run(routes(pr(), [bad_run], [ai_ok]))
        self.assertIn("needs fix", res)
        self.assertIn(("POST", f"/repos/{REPO}/issues/1/labels", {"labels": ["agent:needs-fix"]}), fake.writes)
        # Same failure on three consecutive heads -> needs-human, assigned and mentioned.
        hist = [{"head": h * 12, "fp": "", "count": 1} for h in "bc"]
        st = {"history": hist, "last_head": "c" * 40, "first_fix": "2099-01-01T00:00:00Z"}
        c2, fake2, res2 = run(routes(pr(), [bad_run], [ai_ok]))
        fp = None
        # compute the fingerprint the coordinator produces for this blocker set
        c2.needs_fix(Fake({}), REPO, 1, pr(), set(), None, (probe := {}), al.DEFAULTS, ["check test: assert 1 == 2"])
        fp = probe["history"][-1]["fp"]
        for h in hist:
            h["fp"] = fp
        state_comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]"},
                         "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        _, fake3, res3 = run(routes(pr(), [bad_run], [ai_ok], comments=[state_comment]))
        self.assertIn("needs human", res3)
        self.assertIn(("POST", f"/repos/{REPO}/issues/1/assignees", {"assignees": ["boss"]}), fake3.writes)
        self.assertTrue(any(w[1].endswith("/issues/1/comments") and "@boss" in w[2]["body"] for w in fake3.writes))

    def test_stuck_rules(self):
        cfg = al.DEFAULTS["stuck"]
        st = {"first_fix": "2099-01-01T00:00:00Z"}
        mk = lambda fps, counts=None: [{"fp": f, "count": (counts or [1] * len(fps))[i]} for i, f in enumerate(fps)]
        self.assertEqual(al.Coordinator.stuck(mk(["a", "b", "c"]), st, cfg), "")
        self.assertIn("same failure", al.Coordinator.stuck(mk(["a", "a", "a"]), st, cfg))
        self.assertIn("oscillating", al.Coordinator.stuck(mk(["a", "b", "a", "b"]), st, cfg))
        self.assertIn("growing", al.Coordinator.stuck(mk(["a", "b", "c"], [1, 2, 3]), st, cfg))
        self.assertIn("hours", al.Coordinator.stuck(mk(["a"]), {"first_fix": "2000-01-01T00:00:00Z"}, cfg))

    def test_flake_is_rerun_with_ci_identity(self):
        flaky = dict(bad_run, output={})
        ci = Fake({})
        r = routes(pr(), [flaky], [ai_ok])
        fake = Fake(r)
        fake.call = (lambda orig: lambda m, p, body=None, accept=None: (200, "curl: (35) SSL_ERROR_SYSCALL")
                     if p.endswith("/logs") else orig(m, p, body, accept))(fake.call)
        out = []
        c = al.Coordinator({"AGENTOPS_OWNERS": "acme"}, token_fn=lambda role, o: role,
                           client=lambda tok: {"coordinator": fake, "ci": ci}[tok], out=out.append)
        self.assertIn("rerun", c.evaluate(REPO, 1))
        self.assertIn(("POST", f"/repos/{REPO}/actions/jobs/2/rerun", None), ci.writes)

    def test_behind_branch_is_updated(self):
        _, fake, res = run(routes(pr(mergeable_state="behind"), [ok_run], [ai_ok]))
        self.assertIn("updated", res)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake.writes)

    def test_clearing_label_then_owner_only(self):
        need = {"context": "risk-gate", "state": "failure", "description": "R2: needs owner-approved or agent-approved"}
        _, fake, res = run(routes(pr(), [ok_run], [ai_ok, need]))
        self.assertEqual(res, "labeled agent-approved")
        owner_only = dict(need, description="R3: needs owner-approved")
        self.assertIn("needs human", run(routes(pr(), [ok_run], [ai_ok, owner_only]))[2])

    def test_merge_deploys_and_owner_paths_escalate(self):
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": True}}))[2]
        self.assertIn("deploys", res)
        files = {f"/repos/{REPO}/pulls/1/files": [{"filename": "infra/prod.tf"}]}
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], policy={"autoland": {"owner_paths": ["infra"]}}, extra=files))[2]
        self.assertIn("owner paths", res)
        merged = run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                            policy={"autoland": {"merge_deploys": True}}))[2]
        self.assertTrue(merged.startswith("merged"))

    def test_owner_overrides_take_precedence(self):
        cfg = {"AGENTOPS_POLICY_OVERRIDES": json.dumps({"ACME/App": {"merge_deploys": True}})}
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": False}}), cfg)[2]
        self.assertIn("deploys", res)

    def test_untrusted_private_gate_is_not_executed(self):
        gate = {f"/repos/{REPO}/contents/governance/merge_gate.py": b64(b"print('evil')")}
        receipt = {"id": 3, "user": {"login": "rev[bot]"},
                   "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":false}} -->' % SHA}
        res = run(routes(pr(), [ok_run], [], comments=[receipt], policy={}, private=True, extra=gate))[2]
        self.assertIn("allowlist", res)

    def test_findings_respect_blocking_severity(self):
        body = ('<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true}} -->\n'
                "- **[HIGH]** `a.py`: real bug\n- **[LOW]** `b.py`: nit\n") % SHA
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        g = Fake({f"/repos/{REPO}/issues/1/comments": [{"id": 1, "user": {"login": "r"}, "body": body}]})
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P1")), 1)
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P3")), 2)
        self.assertIsNone(c.findings(g, REPO, 1, "c" * 40, "P1"))


if __name__ == "__main__":
    unittest.main()
