"""Offline tests for bin/agentops-autoland (no network, no credentials)."""
import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import tempfile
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
        forced = self.routes.get(("status", method, path.split("?")[0]))
        if forced is not None:
            return forced, None
        if path.endswith("/merge"):
            return self.routes.get("merge_status", 200), {"sha": "b" * 40}
        return 200, None

    def get(self, path):
        return self._get(path)

    def pages(self, path, key=None):
        data = self._get(path) or ({key: []} if key else [])
        return data.get(key, []) if key else data


def pr(**kw):
    base = {"state": "open", "draft": False, "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
            "labels": [], "base": {"ref": "main", "repo": {"default_branch": "main"}}, "mergeable_state": "blocked",
            "changed_files": 1,
            "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": REPO}}}
    base.update(kw)
    return base


def receipt(unresolved=False, body_extra="", user=None):
    return {"id": 77, "user": user or {"login": "acme-opencode-reviewer[bot]", "type": "Bot"},
            "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":%s}} -->\n%s'
                    % (SHA, "true" if unresolved else "false", body_extra)}


CLEAN = object()


def routes(pull, runs=(), statuses=(), comments=CLEAN, policy=None, private=False, extra=None):
    if comments is CLEAN:
        comments = [receipt()]
    r = {f"/repos/{REPO}/pulls/1": pull,
         f"/repos/{REPO}/pulls/1/files": [{"filename": "src/app.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+x = 1\n"}],
         f"/repos/{REPO}/commits/{SHA}/check-runs": {"check_runs": list(runs)},
         f"/repos/{REPO}/commits/{SHA}/statuses": list(statuses),
         f"/repos/{REPO}/issues/1/comments": list(comments)}
    if policy is not None:
        r[f"/repos/{REPO}/contents/{'governance' if private else '.github/governance'}/policy.json"] = b64(policy)
    r.update(extra or {})
    return r


def dual_vendor_receipts():
    return [
        receipt(user={"login": "chatgpt-codex-connector[bot]", "type": "Bot"}),
        receipt(user={"login": "deepseek-reviewer[bot]", "type": "Bot"}),
    ]


DUAL_VENDOR_CFG = {"AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot] deepseek-reviewer[bot]"}


def run(r, cfg=None, ci=None):
    fake = Fake(r)
    fakes = {"coordinator": fake, "ci": ci}
    out = []
    c = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss",
                        "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]", **(cfg or {})},
                       token_fn=lambda role, owner: role if fakes.get(role) else None,
                       client=lambda tok: fakes[tok], out=out.append)
    return c, fake, c.evaluate(REPO, 1)


ACT = {"slug": "github-actions"}
ok_run = {"id": 1, "name": "test", "status": "completed", "conclusion": "success", "app": ACT}
bad_run = {"id": 2, "name": "test", "status": "completed", "conclusion": "failure", "output": {"title": "assert 1 == 2"}, "app": ACT}
GHA = {"login": "github-actions[bot]"}
ai_ok = {"context": "ai-review", "state": "success", "description": "Reviewer evidence covers this head", "creator": GHA}
risk_ok = {"context": "risk-gate", "state": "success", "description": "R1: review verified", "creator": GHA}
REVIEWER = {"login": "acme-opencode-reviewer[bot]", "type": "Bot"}


def carry_diff(index="1111111..2222222", start=10, context="def run():", body=("-old", "+new")):
    return "\n".join([
        "diff --git a/infra/prod.tf b/infra/prod.tf",
        f"index {index} 100644",
        "--- a/infra/prod.tf",
        "+++ b/infra/prod.tf",
        f"@@ -{start},{2 + sum(not b.startswith('+') for b in body)} +{start},{2 + sum(not b.startswith('-') for b in body)} @@ {context}",
        " keep",
        *body,
        " keep",
        "",
    ])


class AutolandTests(unittest.TestCase):
    def test_merges_green_public_pr_pinned_to_head(self):
        _, fake, res = run(routes(pr(), [ok_run], [ai_ok, risk_ok]))
        self.assertTrue(res.startswith("merged"))
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": SHA}), fake.writes)
        self.assertIn(("DELETE", f"/repos/{REPO}/git/refs/heads/feat/x", None), fake.writes)

    def test_only_the_builder_bot_and_default_branch(self):
        _, fake, res = run(routes(pr(user={"login": "someone", "type": "User"}), [ok_run], [ai_ok]))
        self.assertEqual(res, "skip")
        self.assertEqual(fake.writes, [])
        # A human account named like the App is not the App.
        self.assertEqual(run(routes(pr(user={"login": "cgl-agent-builder[bot]", "type": "User"}), [ok_run], [ai_ok]))[2], "skip")
        self.assertEqual(run(routes(pr(base={"ref": "release", "repo": {"default_branch": "main"}}), [ok_run], [ai_ok]))[2], "skip")

    def test_configured_user_author_is_handled(self):
        user_pr = pr(user={"login": "boss", "type": "User"})
        self.assertEqual(run(routes(user_pr, [ok_run], [risk_ok]))[2], "skip")
        cfg = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] boss"}
        self.assertTrue(run(routes(user_pr, [ok_run], [risk_ok]), cfg)[2].startswith("merged"))
        bot_named_boss = pr(user={"login": "boss", "type": "Bot"})
        self.assertEqual(run(routes(bot_named_boss, [ok_run], [risk_ok]), cfg)[2], "skip")

    def test_dependabot_update_types(self):
        t = al.update_type_from_commit
        def msg(subject, *types):
            deps = "\n".join(f"- dependency-name: x\n  update-type: version-update:{ut}" for ut in types)
            return f"{subject}\n\n---\nupdated-dependencies:\n{deps}\n...\n"
        self.assertEqual(t(msg("Bump requests from 2.31.0 to 2.31.1", "semver-patch")), "patch")
        self.assertEqual(t(msg("Bump requests from 2.31.0 to 2.32.0", "semver-minor")), "minor")
        self.assertEqual(t(msg("Bump actions/checkout from 4.1.0 to 5.0.0", "semver-major")), "major")
        self.assertEqual(t(msg("Bump foo from 0.3.1 to 0.4.0", "semver-minor")), "major")
        self.assertEqual(t(msg("Bump foo from 0.5.1 to 1.5.0", "semver-major")), "major")
        def grouped_msg(subject, *pairs):
            deps = "\n".join(f"- dependency-name: {name}\n  update-type: version-update:{ut}" for name, ut in pairs)
            return f"{subject}\n\n---\nupdated-dependencies:\n{deps}\n...\n"
        self.assertEqual(t(grouped_msg("Bump group\nUpdates a from 1.0.0 to 1.0.1\nUpdates b from 2.1.0 to 2.2.0", ("a", "semver-patch"), ("b", "semver-minor"))), "minor")
        self.assertEqual(t(grouped_msg("Bump group\nUpdates a from 1.0.0 to 1.0.1", ("a", "semver-patch"), ("b", "semver-minor"))), "unknown")
        self.assertEqual(t(grouped_msg("Bump group\nUpdates foobar from 1.0.0 to 1.0.1", ("foobar", "semver-patch"), ("foo", "semver-minor"))), "unknown")
        self.assertEqual(t("Bump group\n\n---\nupdated-dependencies:\n- dependency-name: a\n  update-type: version-update:semver-patch\n- dependency-name: b\n"), "unknown")
        self.assertEqual(t(msg("Bump group without versions", "semver-patch", "semver-minor")), "unknown")
        self.assertEqual(t(msg("Bump group", "semver-patch", "semver-patch")), "patch")
        self.assertEqual(t(msg("Bump group", "semver-patch", "semver-major")), "major")
        self.assertEqual(t(msg("Bump group foo from 0.2.0 to 0.3.0", "semver-patch", "semver-minor")), "major")
        self.assertEqual(t("Bump x from 1.0.0 to 1.0.1"), "unknown")

    def test_dependabot_minor_merges_without_review_major_escalates(self):
        cfg = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] dependabot[bot]"}
        def dep_commit(subject, semver, verified=True, author="dependabot[bot]"):
            body = f"{subject}\n\n---\nupdated-dependencies:\n- dependency-name: x\n  update-type: version-update:{semver}\n"
            return [{"author": {"login": author}, "commit": {"message": body, "verification": {"verified": verified}}}]
        def dep(title):
            return pr(user={"login": "dependabot[bot]", "type": "Bot"}, title=title,
                      head={"sha": SHA, "ref": "dependabot/pip/x", "repo": {"full_name": REPO}})
        global routes
        base_routes = routes
        minor_c = dep_commit("Bump x from 1.2.0 to 1.3.0", "semver-minor")
        major_c = dep_commit("Bump x from 1.2.0 to 2.0.0", "semver-major")
        routes = lambda *a, **k: {**base_routes(*a, **k), f"/repos/{REPO}/pulls/1/commits": minor_c}
        self.assertTrue(run(routes(dep("Edited title does not matter"), [ok_run], [risk_ok], comments=[]), cfg)[2].startswith("merged"))
        self.assertIn("needs fix", run(routes(dep("Bump x"), [bad_run], [risk_ok], comments=[]), cfg)[2])
        # a failing governance status still blocks the fast path
        tpl_fail = dict(risk_ok, context="pr-template", state="failure", description="missing sections")
        self.assertIn("needs fix", run(routes(dep("Bump x"), [ok_run], [risk_ok, tpl_fail], comments=[]), cfg)[2])
        # major update: cannot bypass via edited patch title; requires AI review (or owner if configured)
        routes = lambda *a, **k: {**base_routes(*a, **k), f"/repos/{REPO}/pulls/1/commits": major_c}
        major = dep("Bump x from 1.2.0 to 1.2.1")
        self.assertEqual(run(routes(major, [ok_run], [risk_ok], comments=[]), cfg)[2], "wait")
        self.assertTrue(run(routes(major, [ok_run], [risk_ok]), cfg)[2].startswith("merged"))
        self.assertIn("major", run(routes(major, [ok_run], [risk_ok], policy={"autoland": {"dependabot_major": "owner"}}), cfg)[2])
        # foreign or unverified commit: no fast path, AI review required
        routes = lambda *a, **k: {**base_routes(*a, **k), f"/repos/{REPO}/pulls/1/commits":
                                  minor_c + dep_commit("fix", "semver-patch", author="someone")}
        self.assertEqual(run(routes(dep("Bump x"), [ok_run], [risk_ok], comments=[]), cfg)[2], "wait")
        routes = lambda *a, **k: {**base_routes(*a, **k), f"/repos/{REPO}/pulls/1/commits":
                                  dep_commit("Bump x", "semver-patch", verified=False)}
        self.assertEqual(run(routes(dep("Bump x"), [ok_run], [risk_ok], comments=[]), cfg)[2], "wait")
        routes = base_routes

    def test_advisory_clock_starts_during_ci_and_resets_per_head(self):
        pending = dict(ok_run, status="in_progress")
        _, fake, result = run(routes(pr(), [pending], [risk_ok], comments=[]))
        self.assertEqual(result, "wait")
        body = next(data["body"] for _, path, data in fake.writes if path.endswith("/comments"))
        state = json.loads(body[len(al.STATE_MARK):body.index(" -->")])
        self.assertEqual(state["ai_head"], SHA)
        self.assertIn("ai_since", state)

        def check(minutes, head=SHA, policy=None, runs=None):
            state.update(ai_head=head, ai_since=al.iso(al.now() - al.timedelta(minutes=minutes)))
            comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                       "body": f"{al.STATE_MARK}{json.dumps(state)} -->"}
            return run(routes(pr(), runs or [ok_run], [risk_ok], comments=[comment], policy=policy))[2]

        self.assertEqual(check(29), "wait")
        self.assertTrue(check(30).startswith("merged"))
        self.assertEqual(check(31, head="b" * 40), "wait")
        self.assertTrue(check(6, policy={"autoland": {"ai_review_wait_minutes": 5}}).startswith("merged"))
        self.assertEqual(check(31, policy={"ai_review": "required"}), "wait")
        self.assertEqual(check(31, runs=[pending]), "wait")
        self.assertIn("needs fix", check(31, runs=[bad_run]))

    def test_advisory_without_configured_reviewers_does_not_wait(self):
        self.assertEqual(run(routes(pr(), [ok_run], [risk_ok], comments=[]))[2], "wait")
        result = run(routes(pr(), [ok_run], [risk_ok], comments=[]), cfg={"AGENTOPS_REVIEWER_LOGINS": ""})[2]
        self.assertTrue(result.startswith("merged"), result)

    def test_advisory_owner_card_and_p0(self):
        risk = dict(risk_ok, state="failure", description="R2: needs owner-approved")
        p0 = receipt(True, "- **[P0]** important\n- **[LOW]** nit")
        self.assertTrue(run(routes(pr(), [ok_run], [risk_ok], comments=[p0]))[2].startswith("merged"))
        for comments, expected in [([p0], "2 条意见，最高 P0"), ([], "无回执（建议性，未阻塞）")]:
            policy = {"ai_review": "advisory", "autoland": {"ai_review_wait_minutes": 0}}
            _, fake, result = run(routes(pr(), [ok_run], [risk], comments=comments, policy=policy))
            self.assertIn("needs human", result)
            card = next(data["body"] for _, path, data in fake.writes
                        if path.endswith("/comments") and "Owner Decision Card" in data["body"])
            self.assertIn(expected, card)
            self.assertFalse(any(path.endswith("/merge") for _, path, _ in fake.writes))

    def test_advisory_receipt_during_wait_updates_state_and_card(self):
        _, fake, result = run(routes(pr(), [ok_run], [risk_ok], comments=[]))
        self.assertEqual(result, "wait")
        body = next(data["body"] for _, path, data in fake.writes if path.endswith("/comments"))
        state = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": body}
        policy = {"autoland": {"merge_deploys": True}}
        _, fake, result = run(routes(pr(), [ok_run], [risk_ok], policy=policy,
                                     comments=[state, receipt(True, "- **[HIGH]** issue")]))
        self.assertIn("needs human", result)
        bodies = [data["body"] for _, _, data in fake.writes if data and "body" in data]
        self.assertTrue(any("Owner Decision Card" in b and "最高 P1" in b for b in bodies))
        self.assertTrue(any(b.startswith(al.STATE_MARK) and "最高 P1" in b for b in bodies))

    def test_advisory_receipt_without_optional_fields_counts_as_clean(self):
        bare = {"id": 78, "user": {"login": "acme-opencode-reviewer[bot]", "type": "Bot"},
                "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed",'
                        '"coverage":""}} -->' % SHA}
        c, _, _ = run(routes(pr(), [ok_run], [risk_ok], comments=[bare]))
        pol = {"_review_age_hours": 168}
        self.assertEqual(c.advisory_summary(None, REPO, 1, SHA, [bare], pol), "0 条意见（建议性）")

    def test_advisory_stale_receipts_wait_and_behind_branch_can_progress(self):
        expired = dict(receipt(), updated_at="2000-01-01T00:00:00Z")
        wrong_head = dict(receipt(), body=receipt()["body"].replace(SHA, "b" * 40))
        self.assertEqual(run(routes(pr(), [ok_run], [risk_ok], comments=[expired, wrong_head]))[2], "wait")
        policy = {"autoland": {"ai_review_wait_minutes": 0}}
        result = run(routes(pr(mergeable_state="behind"), [ok_run], [], comments=[], policy=policy))[2]
        self.assertIn("updated branch", result)

    def test_ai_review_status_alone_is_not_review_evidence(self):
        # A workflow can post any status as github-actions[bot]; only reviewer receipts count.
        self.assertEqual(run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[]))[2], "wait")

    def test_unparsable_unresolved_findings_block(self):
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[receipt(True, "| table | format |")], policy={"ai_review": "required"}))[2]
        self.assertIn("needs fix", res)

    def test_forged_state_comment_is_ignored(self):
        st = {"waiting_head": SHA, "waiting_since": "2000-01-01T00:00:00Z"}
        forged = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "User"},
                  "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        self.assertEqual(run(routes(pr(), [ok_run], [risk_ok], comments=[forged]))[2], "wait")

    def test_governance_paths_always_need_the_owner(self):
        files = {f"/repos/{REPO}/pulls/1/files": [{"filename": ".github/governance/policy.json"}]}
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], extra=files))[2]
        self.assertIn("needs human (RED)", res)

    def test_coordinator_repository_changes_need_the_owner(self):
        os.environ["GITHUB_REPOSITORY"] = REPO
        try:
            self.assertIn("coordinator itself", run(routes(pr(), [ok_run], [risk_ok]))[2])
        finally:
            del os.environ["GITHUB_REPOSITORY"]

    def test_invalid_policy_is_skipped_not_crashing(self):
        res = run(routes(pr(), [bad_run], [risk_ok], policy={"autoland": {"stuck": 5}}))[2]
        self.assertIn("invalid policy", res)

    def test_repository_policy_cannot_disable_review(self):
        res = run(routes(pr(), [ok_run], [risk_ok], comments=[], policy={"ai_review": "required", "autoland": {"require_review": False}}))[2]
        self.assertEqual(res, "wait")

    def test_receipt_from_non_reviewer_is_ignored_and_review_is_required(self):
        body = '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":false}} -->' % SHA
        fake_receipt = receipt(user={"login": "cgl-agent-builder[bot]", "type": "Bot"})
        self.assertEqual(run(routes(pr(), [ok_run], [risk_ok], comments=[fake_receipt]))[2], "wait")
        squatter = receipt(user={"login": "evil-reviewer[bot]", "type": "Bot"})
        self.assertEqual(run(routes(pr(), [ok_run], [risk_ok], comments=[squatter]))[2], "wait")
        self.assertTrue(run(routes(pr(), [ok_run], [risk_ok], comments=[receipt()]))[2].startswith("merged"))

    def test_waiting_escalates_after_max_hours(self):
        st = {"waiting_head": SHA, "waiting_since": "2000-01-01T00:00:00Z"}
        comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                   "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        res = run(routes(pr(), [ok_run], [risk_ok], comments=[comment], policy={"ai_review": "required"}))[2]
        self.assertIn("waiting too long", res)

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
        # Same failure on three consecutive heads -> record for the Coordinator without paging the Owner.
        hist = [{"head": h * 12, "fp": "", "count": 1} for h in "bc"]
        st = {"history": hist, "last_head": "c" * 40, "first_fix": "2099-01-01T00:00:00Z"}
        c2, fake2, res2 = run(routes(pr(), [bad_run], [ai_ok]))
        # compute the fingerprint the coordinator produces for this blocker set
        c2.needs_fix(Fake({}), REPO, 1, pr(), set(), None, (probe := {}), al.DEFAULTS, ["check test: assert 1 == 2"])
        fp = probe["history"][-1]["fp"]
        for h in hist:
            h["fp"] = fp
        state_comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                         "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        _, fake3, res3 = run(routes(pr(), [bad_run], [ai_ok], comments=[state_comment]))
        self.assertIn("needs human", res3)
        self.assertFalse(any(w[1].endswith("/assignees") for w in fake3.writes))
        self.assertFalse(any(w[1].endswith("/issues/1/comments") and "@boss" in w[2]["body"] for w in fake3.writes))

    def test_stuck_rules(self):
        cfg = al.DEFAULTS["stuck"]
        st = {"first_fix": "2099-01-01T00:00:00Z"}
        mk = lambda fps, counts=None: [{"fp": f, "count": (counts or [1] * len(fps))[i]} for i, f in enumerate(fps)]
        self.assertEqual(al.Coordinator.stuck(mk(["a", "b", "c", "d", "e"]), st, cfg), "")
        self.assertIn("5 fix rounds", al.Coordinator.stuck(mk(["a", "b", "c", "d", "e", "f"]), st, cfg))
        self.assertEqual(al.Coordinator.stuck(mk(["a", "b", "c", "d", "e", "f"]), st, {**cfg, "max_fix_rounds": 0}), "")
        self.assertIn("same failure", al.Coordinator.stuck(mk(["a", "a", "a"]), st, cfg))
        self.assertIn("oscillating", al.Coordinator.stuck(mk(["a", "b", "a", "b"]), st, cfg))
        self.assertIn("growing", al.Coordinator.stuck(mk(["a", "b", "c"], [1, 2, 3]), st, cfg))
        self.assertIn("hours", al.Coordinator.stuck(mk(["a"]), {"first_fix": "2000-01-01T00:00:00Z"}, cfg))

    def test_review_threshold_mirrors_the_gate(self):
        pol = {"blocking_severity": "P2", "_blocking_severity_by_tier": None}
        self.assertEqual(al.review_threshold(pol, "R1"), "P1")
        self.assertEqual(al.review_threshold(pol, "R0"), "P1")
        self.assertEqual(al.review_threshold(pol, "R2"), "P2")
        self.assertEqual(al.review_threshold(pol, None), "P2")
        self.assertEqual(al.review_threshold({**pol, "blocking_severity": "P0"}, "R1"), "P0")
        self.assertEqual(al.review_threshold({**pol, "blocking_severity": "p0"}, "R1"), "P0")
        tiers = {**pol, "_blocking_severity_by_tier": {"R1": "P2"}}
        self.assertEqual(al.review_threshold(tiers, "R1"), "P2")

    def test_owner_label_accepts_only_earlier_receipts(self):
        body = ('<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true}} -->\n'
                "- **[HIGH]** `a.py`: real bug\n- **[MEDIUM]** `m.py`: disputed\n") % SHA
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        g = Fake({f"/repos/{REPO}/issues/1/comments": [
            {"id": 1, "user": REVIEWER, "body": body, "updated_at": "2026-01-01T10:00:00Z"}]})
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P2")), 2)
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P2", owner_accepted_at="2026-01-01T11:00:00Z")), 1)
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P2", owner_accepted_at="2026-01-01T09:00:00Z")), 2)

    def test_review_limit_reads_tier_and_owner_label(self):
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        pol = {"blocking_severity": "P2", "_blocking_severity_by_tier": None}
        r1 = {"risk-gate": {"description": "R1: review verified"}}
        self.assertEqual(c.review_limit(Fake({}), REPO, 1, SHA, [], r1, pol),
                         {"threshold": "P1", "owner_accepted_at": None})
        r2 = {"risk-gate": {"description": "R2: needs owner-approved"}}
        self.assertEqual(c.review_limit(Fake({}), REPO, 1, SHA, [], r2, pol)["threshold"], "P2")
        c.is_owner_approved = lambda *a, **k: True
        g = Fake({f"/repos/{REPO}/issues/1/timeline": [
            {"event": "labeled", "label": {"name": al.OWNER_OK}, "created_at": "2026-01-01T11:00:00Z"}]})
        self.assertEqual(c.review_limit(g, REPO, 1, SHA, [al.OWNER_OK], r2, pol),
                         {"threshold": "P2", "owner_accepted_at": "2026-01-01T11:00:00Z"})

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

    def test_failure_already_on_default_branch_is_not_the_authors(self):
        base = {f"/repos/{REPO}/commits/main/check-runs": {"check_runs": [bad_run]}}
        res = run(routes(pr(), [bad_run], [risk_ok], extra=base))[2]
        self.assertIn("default branch already fails", res)

    def test_cancelled_check_is_rerun_not_sent_to_the_author(self):
        cancelled = dict(bad_run, conclusion="cancelled", output={})
        ci = Fake({})
        fake = Fake(routes(pr(), [cancelled], [risk_ok]))
        fake.call = (lambda orig: lambda m, p, body=None, accept=None: (200, "")
                     if p.endswith("/logs") else orig(m, p, body, accept))(fake.call)
        c = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                           token_fn=lambda role, o: role, client=lambda tok: {"coordinator": fake, "ci": ci}[tok],
                           out=lambda *_: None)
        self.assertIn("rerun", c.evaluate(REPO, 1))

    def test_unmet_requirements_wait_instead_of_counting_refusals(self):
        r = routes(pr(), [ok_run], [risk_ok])
        r["merge_status"] = 405
        self.assertEqual(run(r)[2], "wait")

    def test_newest_status_per_context_wins(self):
        old_fail = dict(risk_ok, state="failure", description="R2: needs owner-approved or agent-approved")
        # list endpoint is newest first: success (new) then failure (old)
        self.assertTrue(run(routes(pr(), [ok_run], [risk_ok, old_fail]))[2].startswith("merged"))

    def test_behind_branch_is_updated(self):
        _, fake, res = run(routes(pr(mergeable_state="behind"), [ok_run], [ai_ok]))
        self.assertIn("updated", res)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake.writes)

    def test_clearing_label_then_owner_only(self):
        need = {"context": "risk-gate", "state": "failure", "description": "R2: needs owner-approved or agent-approved"}
        need["creator"] = GHA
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
        # Unverified owner-approved label (no clearing-label status or owner timeline event) must NOT bypass.
        unverified = run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                policy={"autoland": {"merge_deploys": True}}))[2]
        self.assertIn("deploys", unverified)
        # Verified clearing-label status bound to this head allows merge.
        owner_clear = {"context": "clearing-label", "state": "success",
                       "description": "owner-approved for PR 1 at event 99 on this head", "creator": GHA}
        merged = run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok, owner_clear],
                            policy={"autoland": {"merge_deploys": True}}))[2]
        self.assertTrue(merged.startswith("merged"))

    def test_agent_requested_workflow_runs_only_if_allowed(self):
        ci = Fake({})
        r = routes(pr(labels=[{"name": "agentops:run/visual.yml"}]), [ok_run], [ai_ok, risk_ok],
                   policy={"autoland": {"agent_dispatch": ["visual.yml"]}})
        fake = Fake(r)
        c = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                           token_fn=lambda role, o: role,
                           client=lambda tok: {"coordinator": fake, "ci": ci}[tok], out=lambda *_: None)
        c.evaluate(REPO, 1)
        self.assertIn(("POST", f"/repos/{REPO}/actions/workflows/visual.yml/dispatches", {"ref": "main", "inputs": {"pr": "1"}}), ci.writes)
        self.assertTrue(any(w[0] == "DELETE" and "agentops%3Arun%2Fvisual.yml" in w[1] for w in fake.writes))
        ci2 = Fake({})
        r2 = routes(pr(labels=[{"name": "agentops:run/deploy.yml"}]), [ok_run], [ai_ok, risk_ok], policy={"autoland": {}})
        fake2 = Fake(r2)
        c2 = al.Coordinator({"AGENTOPS_OWNERS": "acme"}, token_fn=lambda role, o: role,
                            client=lambda tok: {"coordinator": fake2, "ci": ci2}[tok], out=lambda *_: None)
        c2.evaluate(REPO, 1)
        self.assertEqual(ci2.writes, [])

    def _ops(self, labels, policy, user=None, ci=True, fresh=None, statuses=None, body=""):
        issue = {"number": 5, "state": "open", "labels": [{"name": x} for x in labels], "body": body,
                 "user": user or {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                 "repository_url": f"https://api.github.com/repos/{REPO}"}
        fake = Fake({f"/repos/{REPO}": {"default_branch": "main"},
                     f"/repos/{REPO}/contents/.github/governance/policy.json": b64(policy),
                     "/search/issues": {"items": [issue]},
                     f"/repos/{REPO}/issues/5": fresh if fresh is not None else issue})
        cif = Fake(dict(statuses or {})) if ci else None
        for key, code in (statuses or {}).items():
            fake.routes[key] = code
        c = al.Coordinator({"AGENTOPS_OWNERS": "acme"}, token_fn=lambda role, o: role if role == "coordinator" or cif else None,
                           client=lambda tok: {"coordinator": fake, "ci": cif}[tok], out=lambda *_: None)
        return c.reconcile(), fake, cif

    def test_ops_request_runs_only_allowlisted_default_branch_workflows(self):
        pol = {"autoland": {"ops_dispatch": ["guard.yml"], "ops_toggle": ["research.yml"]}}
        res, fake, ci = self._ops(["agentops:run/guard.yml", "agentops:disable/research.yml"], pol)
        self.assertIn(("POST", f"/repos/{REPO}/actions/workflows/guard.yml/dispatches", {"ref": "main"}), ci.writes)
        self.assertIn(("PUT", f"/repos/{REPO}/actions/workflows/research.yml/disable", None), ci.writes)
        self.assertTrue(any(w[0] == "DELETE" and "agentops%3Arun%2Fguard.yml" in w[1] for w in fake.writes))
        self.assertIn(("PATCH", f"/repos/{REPO}/issues/5", {"state": "closed", "state_reason": "completed"}), fake.writes)
        # Each list allows only its own action: a toggle entry cannot be started and vice versa.
        res, fake, ci = self._ops(["agentops:run/research.yml", "agentops:enable/guard.yml"], pol)
        self.assertEqual(ci.writes, [])
        self.assertTrue(any("refused" in (w[2] or {}).get("body", "") for w in fake.writes if w[0] == "POST"))

    def test_ops_request_reads_long_workflow_names_from_the_body(self):
        # Label names are capped at 50 characters, so a bare label takes its files from the body.
        long_wf = "tqqq-v9-free-ohlcv-assurance-calibration.yml"
        pol = {"autoland": {"ops_toggle": [long_wf, "research.yml"]}}
        body = f"Pause.\nagentops-workflow: {long_wf}\n  agentops-workflow: `research.yml`\nagentops-workflow: deploy.yml\n"
        _res, fake, ci = self._ops(["agentops:disable"], pol, body=body)
        self.assertIn(("PUT", f"/repos/{REPO}/actions/workflows/{long_wf}/disable", None), ci.writes)
        self.assertIn(("PUT", f"/repos/{REPO}/actions/workflows/research.yml/disable", None), ci.writes)
        self.assertNotIn(("PUT", f"/repos/{REPO}/actions/workflows/deploy.yml/disable", None), ci.writes)
        comment = next(w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments"))
        self.assertIn("`disable deploy.yml`: refused", comment)
        self.assertTrue(any(w[0] == "DELETE" and w[1].endswith("/labels/agentops%3Adisable") for w in fake.writes))
        # A bare label with no workflow lines runs nothing and leaves the issue open.
        _res, fake, ci = self._ops(["agentops:disable"], pol, body="no list")
        self.assertEqual(ci.writes, [])
        self.assertFalse([w for w in fake.writes if w[0] == "PATCH"])

    def test_ops_request_rechecks_the_live_issue(self):
        pol = {"autoland": {"ops_dispatch": ["guard.yml"]}}
        live = {"number": 5, "state": "open", "labels": [], "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"}}
        _res, fake, ci = self._ops(["agentops:run/guard.yml"], pol, fresh=live)
        self.assertEqual((ci.writes, [w for w in fake.writes if w[0] != "GET"]), ([], []))
        _res, fake, ci = self._ops(["agentops:run/guard.yml"], pol, fresh={**live, "state": "closed"})
        self.assertEqual(ci.writes, [])

    def test_ops_request_runs_once_and_never_retries(self):
        pol = {"autoland": {"ops_dispatch": ["guard.yml"]}}
        label_path = f"/repos/{REPO}/issues/5/labels/agentops%3Arun%2Fguard.yml"
        # Another pass already claimed the label: nothing runs and nothing is posted.
        _res, fake, ci = self._ops(["agentops:run/guard.yml"], pol, statuses={("status", "DELETE", label_path): 404})
        self.assertEqual(ci.writes, [])
        self.assertFalse([w for w in fake.writes if w[0] in ("POST", "PATCH")])
        # A failed dispatch is reported once and the issue stays open for the agent to ask again.
        dispatch = f"/repos/{REPO}/actions/workflows/guard.yml/dispatches"
        _res, fake, ci = self._ops(["agentops:run/guard.yml"], pol, statuses={("status", "POST", dispatch): 500})
        self.assertEqual(len([w for w in ci.writes if w[1] == dispatch]), 1)
        body = next(w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments"))
        self.assertIn("failed (500)", body)
        self.assertFalse([w for w in fake.writes if w[0] == "PATCH"])

    def test_ops_request_ignores_other_authors_and_missing_ci(self):
        pol = {"autoland": {"ops_dispatch": ["guard.yml"]}}
        res, fake, ci = self._ops(["agentops:run/guard.yml"], pol, user={"login": "cgl-agent-builder[bot]", "type": "User"})
        self.assertEqual((res[-1], fake.writes, ci.writes), ("skip", [], []))
        res, fake, _ = self._ops(["agentops:run/guard.yml"], pol, ci=False)
        self.assertNotIn(("PATCH", f"/repos/{REPO}/issues/5", {"state": "closed", "state_reason": "completed"}), fake.writes)

    def test_owner_overrides_take_precedence(self):
        cfg = {"AGENTOPS_POLICY_OVERRIDES": json.dumps({"ACME/App": {"merge_deploys": True}})}
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": False}}), cfg)[2]
        self.assertIn("deploys", res)

    def test_untrusted_private_gate_is_not_executed(self):
        marker = Path(tempfile.gettempdir()) / f"agentops-gate-ran-{os.getpid()}"
        gate = {f"/repos/{REPO}/contents/governance/merge_gate.py": b64(f"open({str(marker)!r}, 'w').write('x')".encode())}
        receipt = {"id": 3, "user": REVIEWER,
                   "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":false}} -->' % SHA}
        res = run(routes(pr(), [ok_run], [], comments=[receipt], policy={}, private=True, extra=gate))[2]
        self.assertIn("allowlist", res)
        self.assertFalse(marker.exists(), "unlisted gate code must not run")

    def test_findings_respect_blocking_severity(self):
        body = ('<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true}} -->\n'
                "- **[HIGH]** `a.py`: real bug\n- **[MEDIUM]** `m.py`: logic bug\n- **[LOW]** `b.py`: nit\n") % SHA
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        g = Fake({f"/repos/{REPO}/issues/1/comments": [{"id": 1, "user": REVIEWER, "body": body}]})
        self.assertEqual(al.DEFAULTS["blocking_severity"], "P2")
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P1")), 1)
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P2")), 2)
        self.assertEqual(len(c.findings(g, REPO, 1, SHA, "P3")), 3)
        self.assertIsNone(c.findings(g, REPO, 1, "c" * 40, "P2"))

    def test_workflow_403_merge_refusal_escalates_immediately_without_retry(self):
        extra = {f"/repos/{REPO}/pulls/1/files": [{"filename": ".github/workflows/ci.yml"}]}
        r = routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok,
                   {"context": "clearing-label", "state": "success",
                    "description": "owner-approved for PR 1 at event 10 on this head", "creator": GHA}], extra=extra)
        r["merge_status"] = 403
        _, fake, res = run(r)
        self.assertIn("needs human", res)
        self.assertIn(".github/workflows", res)
        comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
        self.assertTrue(any("@boss needs a human" in b and ".github/workflows" in b for b in comments))
        self.assertTrue(any(w[0] == "POST" and w[1].endswith("/labels") and "needs-human" in w[2]["labels"] for w in fake.writes))

        # Subsequent event on the same head after escalation does not retry PUT /merge.
        state_comment = next(b for b in comments if "agentops-state" in b)
        receipt = {
            "id": 3,
            "user": REVIEWER,
            "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":false}} -->' % SHA,
        }
        r2 = routes(
            pr(labels=[{"name": "owner-approved"}, {"name": "needs-human"}]),
            [ok_run],
            [ai_ok, risk_ok,
             {"context": "clearing-label", "state": "success",
              "description": "owner-approved for PR 1 at event 10 on this head", "creator": GHA}],
            comments=[receipt, {"id": 9, "user": {"login": "acme-coordinator[bot]", "type": "Bot"}, "body": state_comment}],
            extra=extra,
        )
        r2["merge_status"] = 403
        _, fake2, res2 = run(r2, {"AGENTOPS_COORDINATOR_LOGIN": "acme-coordinator[bot]"})
        self.assertIn("needs human", res2)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake2.writes))

    def test_empty_coordinator_login_env_falls_back_to_default(self):
        st = {"waiting_head": SHA, "waiting_since": "2000-01-01T00:00:00Z"}
        comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
                   "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        res = run(routes(pr(), [ok_run], [risk_ok], comments=[comment], policy={"ai_review": "required"}),
                  {"AGENTOPS_COORDINATOR_LOGIN": ""})[2]
        self.assertIn("waiting too long", res)

    def test_dual_provider_findings_cannot_be_erased_by_newer_clean_receipt(self):
        rev_a = {"login": "acme-opencode-reviewer[bot]", "type": "Bot"}
        rev_b = {"login": "acme-ai-reviewer[bot]", "type": "Bot"}
        cfg = {"AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot] acme-ai-reviewer[bot]"}
        bad_a = receipt(True, "- **[HIGH]** `a.py`: injection", user=rev_a)
        clean_b = receipt(False, "Looks good.", user=rev_b)
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[bad_a, clean_b], policy={"ai_review": "required"}), cfg)[2]
        self.assertIn("needs fix", res)

    def test_partial_coverage_and_unknown_severity_fail_closed(self):
        partial = {"id": 80, "user": REVIEWER,
                   "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","coverage":"partial","unresolved_findings":false}} -->' % SHA}
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[partial], policy={"ai_review": "required"}))[2]
        self.assertIn("needs fix", res)
        unknown_sev = receipt(True, "- **[BOGUS]** `a.py`: weird severity")
        res2 = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[unknown_sev], policy={"ai_review": "required"}))[2]
        self.assertIn("needs fix", res2)

    def test_owner_approved_timeline_verification_rejects_bots_and_stale_commits(self):
        bot_tl = {f"/repos/{REPO}/issues/1/timeline": [
            {"event": "committed", "sha": SHA},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"}},
        ]}
        self.assertIn("deploys", run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                            policy={"autoland": {"merge_deploys": True}}, extra=bot_tl))[2])
        stale_tl = {f"/repos/{REPO}/issues/1/timeline": [
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            {"event": "committed", "sha": SHA},
        ]}
        self.assertIn("deploys", run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                            policy={"autoland": {"merge_deploys": True}}, extra=stale_tl))[2])
        valid_tl = {f"/repos/{REPO}/issues/1/timeline": [
            {"event": "committed", "sha": SHA},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
        ]}
        self.assertTrue(run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                   policy={"autoland": {"merge_deploys": True}}, extra=valid_tl))[2].startswith("merged"))
        # Re-approval flow: committed old -> labeled -> committed SHA -> unlabeled -> labeled by owner -> accepted.
        reapprove_tl = {f"/repos/{REPO}/issues/1/timeline": [
            {"event": "committed", "sha": "0" * 40},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            {"event": "committed", "sha": SHA},
            {"event": "unlabeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
        ]}
        self.assertTrue(run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                   policy={"autoland": {"merge_deploys": True}}, extra=reapprove_tl))[2].startswith("merged"))
        # Empty owner login fails closed.
        self.assertIn("deploys", run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok],
                                            policy={"autoland": {"merge_deploys": True}}, extra=valid_tl),
                                     {"AGENTOPS_OWNER_LOGIN": ""})[2])

    def test_structured_findings_and_max_severity_fallback(self):
        c, _, _ = run(routes(pr(), [ok_run], [ai_ok]))
        structured_body = '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true,"findings":[{"severity":"HIGH","file":"a.py","message":"bad"}]}} -->\n- **[MEDIUM]** `b.py`: extra markdown bug' % SHA
        g = Fake({f"/repos/{REPO}/issues/1/comments": [{"id": 1, "user": REVIEWER, "body": structured_body}]})
        found = c.findings(g, REPO, 1, SHA, "P2")
        self.assertEqual(len(found), 2)
        max_only = '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true,"max_severity":"HIGH"}} -->' % SHA
        g2 = Fake({f"/repos/{REPO}/issues/1/comments": [{"id": 2, "user": REVIEWER, "body": max_only}]})
        self.assertEqual(len(c.findings(g2, REPO, 1, SHA, "P1")), 1)
        self.assertEqual(c.findings(g2, REPO, 1, SHA, "P0"), [])
        # Malformed non-dict entries in structured findings fail closed.
        malformed = '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":true,"findings":["bad"]}} -->' % SHA
        g3 = Fake({f"/repos/{REPO}/issues/1/comments": [{"id": 3, "user": REVIEWER, "body": malformed}]})
        self.assertEqual(len(c.findings(g3, REPO, 1, SHA, "P2")), 1)
        # Off-head newer receipt from same reviewer cannot mask on-head blocking receipt.
        on_head_bad = receipt(True, "- **[HIGH]** `a.py`: on-head bug")
        off_head_clean = {"id": 99, "user": REVIEWER,
                          "body": '<!-- ai-review-receipt:v1 {"review":{"commit_sha":"%s","status":"completed","unresolved_findings":false}} -->' % ("9" * 40)}
        g4 = Fake({f"/repos/{REPO}/issues/1/comments": [on_head_bad, off_head_clean]})
        self.assertEqual(len(c.findings(g4, REPO, 1, SHA, "P2")), 1)
        # Stale clearing-label cannot be reused after owner unlabels and non-owner re-labels.
        owner_clear = {"context": "clearing-label", "state": "success",
                       "description": "owner-approved for PR 1 at event 10 on this head", "creator": GHA}
        replay_tl = {f"/repos/{REPO}/issues/1/timeline": [
            {"id": 10, "event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            {"id": 11, "event": "unlabeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            {"id": 12, "event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "cgl-agent-builder[bot]", "type": "Bot"}},
        ]}
        self.assertIn("deploys", run(routes(pr(labels=[{"name": "owner-approved"}]), [ok_run], [ai_ok, risk_ok, owner_clear],
                                            policy={"autoland": {"merge_deploys": True}}, extra=replay_tl))[2])

    def test_escalation_includes_owner_decision_card(self):
        rich_pr = pr(changed_files=4, additions=82, deletions=15)
        _, fake, res = run(routes(rich_pr, [ok_run], [ai_ok, risk_ok], policy={"ai_review": "required", "autoland": {"merge_deploys": True}}))
        self.assertIn("deploys", res)
        comments = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments")]
        card = next(b for b in comments if "Owner Decision Card" in b)
        self.assertIn("@boss needs a human:", card)
        self.assertIn("4 file(s) (+82/-15)", card)
        self.assertIn("1 passed, 0 failed", card)
        self.assertIn("clean (0 blocking findings)", card)
        self.assertIn("`owner-approved`", card)

        # Real failing checks count; approval-gate statuses (risk-gate) NEVER count as failed.
        fail_run = {"name": "unit", "status": "completed", "conclusion": "failure"}
        card_stuck = al.Coordinator.format_decision_card(
            "boss",
            "no progress (same failure)",
            blockers=["finding [HIGH] `a.py`: bug"],
            context={"pr": rich_pr, "runs": [ok_run, fail_run], "statuses": {"risk-gate": {"state": "failure", "description": "R2: needs owner-approved"}}, "found": ["finding [HIGH] `a.py`: bug"]},
        )
        self.assertIn("1 passed, 1 failed", card_stuck)
        self.assertIn("1 blocking finding(s)", card_stuck)
        self.assertIn("Review blockers below", card_stuck)

        # Workflow-403 escalation renders manual merge guidance instead of owner-approved.
        card_wf = al.Coordinator.format_decision_card(
            "boss",
            "modifies .github/workflows (GitHub refused the merge with 403; owner must merge manually)",
            context={"pr": rich_pr, "runs": [ok_run], "statuses": {}, "found": []},
        )
        self.assertIn("must merge manually", card_wf)
        self.assertNotIn("Add `owner-approved`", card_wf)
        # Workflow edits needing approval: the owner adds the label and Autoland merges.
        card_wf_ok = al.Coordinator.format_decision_card(
            "boss", "modifies .github/workflows beyond pure SHA pin updates (x); owner approval needed",
            context={"pr": rich_pr, "runs": [ok_run], "statuses": {}, "found": []},
        )
        self.assertIn("Add `owner-approved` to approve; Autoland then merges", card_wf_ok)
        self.assertNotIn("must merge manually", card_wf_ok)

        # PR body Owner Decision summary flows into the decision card for Telegram alerts.
        dec_pr = pr(
            changed_files=2,
            additions=10,
            deletions=2,
            body="## What changed\n- adjust guard\n\n## Owner Decision\n- 仅调整部署路由过滤规则，建议直接批准\n",
        )
        card_dec = al.Coordinator.format_decision_card(
            "boss",
            "changes owner paths: .github/CODEOWNERS",
            context={"pr": dec_pr, "runs": [ok_run], "statuses": {}, "found": []},
        )
        self.assertIn("- **Decision summary**: 仅调整部署路由过滤规则，建议直接批准", card_dec)

        # Independent diff brief separates neutral diff analysis from author note and attaches signed decision metadata.
        card_indep = al.Coordinator.format_decision_card(
            "boss",
            "changes owner paths: schwab/auth.py",
            context={
                "pr": dec_pr,
                "runs": [ok_run],
                "statuses": {},
                "found": [],
                "independent_brief": "修改 OAuth 刷新重试逻辑；涉及券商认证凭据路径；已有单测覆盖",
                "sensitive_files": ["src/schwab/auth.py"],
                "head_sha": SHA,
                "repo": REPO,
                "pr_number": 1,
                "deploy": False,
            },
        )
        self.assertIn("- **Independent diff brief**: 修改 OAuth 刷新重试逻辑", card_indep)
        self.assertIn("- **Author note**: 仅调整部署路由过滤规则", card_indep)
        self.assertIn("- **Sensitive files**: `src/schwab/auth.py`", card_indep)
        self.assertIn(f'"head_sha": "{SHA}"', card_indep)

        # generate_independent_brief redacts secrets in diff and fails open on errors.
        seen_prompts = []
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_TELEGRAM_LOCALE": "zh"},
            brief_fn=lambda sys_p, usr_p: (seen_prompts.append((sys_p, usr_p)) or "行为改动说明；风险可控；已测"),
        )
        brief = coord.generate_independent_brief(
            REPO, 1, "changes owner paths",
            [{"filename": "auth.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "+token = 'supersecretvalue123'"}],
        )
        self.assertEqual(brief, "行为改动说明；风险可控；已测")
        self.assertIn("[REDACTED]", seen_prompts[0][1])
        self.assertNotIn("supersecretvalue123", seen_prompts[0][1])
        coord_fail = al.Coordinator({"AGENTOPS_OWNERS": "acme"}, brief_fn=lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(coord_fail.generate_independent_brief(REPO, 1, "r", [{"filename": "a.py", "patch": "+x"}]), "")

        # Non-contextual escalations stay concise without stub placeholder rows.
        plain = al.Coordinator.format_decision_card("boss", "private gate missing")
        self.assertNotIn("Owner Decision Card", plain)
        self.assertEqual(plain, "@boss needs a human: private gate missing.")

    def test_decision_card_matches_router_fixture(self):
        # The router parses this card for Telegram alerts (router/test/fixtures/decision-card.md).
        # If the card changes, regenerate the fixture so the router test checks the new layout.
        card = al.Coordinator.format_decision_card(
            "boss", "changes owner paths: .github/CODEOWNERS",
            context={"pr": pr(changed_files=4, additions=82, deletions=15), "runs": [ok_run], "statuses": {}, "found": []})
        fixture = (ROOT / "router/test/fixtures/decision-card.md").read_text()
        self.assertEqual(card + "\n", fixture)

    def test_policy_inherits_top_level_blocking_severity(self):
        med = receipt(True, "- **[MEDIUM]** `a.py`: logic bug")
        # Top-level P1 makes MEDIUM advisory without needing an autoland sub-block override.
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=[med], policy={"ai_review": "required", "blocking_severity": "P1"}))[2]
        self.assertTrue(res.startswith("merged"))

    def test_privileged_workflow_reason(self):
        pin = "a" * 40
        base = f"name: t\non: [pull_request]\npermissions:\n  contents: read\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@{pin}\n      - run: make test\n"
        self.assertEqual(al.privileged_workflow_reason(base), "")
        self.assertEqual(al.privileged_workflow_reason(base + "        env:\n          T: ${{ secrets.GITHUB_TOKEN }}\n"), "")
        for label, text in [
            ("secret", base + "        env:\n          K: ${{ secrets.API_KEY }}\n"),
            ("inherit", base + "  r:\n    uses: o/r/.github/workflows/x.yml@" + pin + "\n    secrets: inherit\n"),
            ("environment", base.replace("    runs-on", "    environment: prod\n    runs-on")),
            ("oidc", base.replace("contents: read", "contents: read\n  id-token: write")),
            ("write", base.replace("contents: read", "contents: write")),
            ("target", base.replace("[pull_request]", "[pull_request_target]")),
            ("no-perms", base.replace("permissions:\n  contents: read\n", "")),
            ("unpinned", base.replace(f"@{pin}", "@v4")),
            ("secret-index", base + "        env:\n          K: ${{ secrets['API_KEY'] }}\n"),
            ("secret-dump", base + "      - run: echo '${{ toJSON(secrets) }}'\n"),
            ("flow-write", base.replace("permissions:\n  contents: read\n", "permissions: {contents: write}\n")),
            ("job-flow-write", base.replace("    runs-on", "    permissions: { pull-requests: write }\n    runs-on")),
            ("docker", base + "      - uses: docker://alpine:3\n"),
            ("quoted-flow-write", base.replace("permissions:\n  contents: read\n", 'permissions: { "contents": "write" }\n')),
            ("quoted-block-write", base.replace("contents: read", '"contents": write')),
            ("flow-environment", base.replace("jobs:\n", "jobs:\n  d: {runs-on: ubuntu-latest, environment: prod}\n")),
            ("self-hosted", base.replace("ubuntu-latest", "[self-hosted, linux]")),
            ("flow-uses", base + "      - {uses: actions/cache@v4}\n"),
        ]:
            with self.subTest(case=label):
                self.assertNotEqual(al.privileged_workflow_reason(text), "")

    def test_unprivileged_workflow_edit_merges_without_owner(self):
        pin = "a" * 40
        wf = f"name: t\non: [pull_request]\npermissions:\n  contents: read\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@{pin}\n      - run: make test\n"
        wf_lines = wf.splitlines()
        patch = f"@@ -0,0 +1,{len(wf_lines)} @@\n" + "\n".join(f"+{ln}" for ln in wf_lines) + "\n"
        files = [{"filename": ".github/workflows/tests.yml", "status": "added", "additions": len(wf_lines), "deletions": 0, "patch": patch}]
        extra = {f"/repos/{REPO}/pulls/1/files": files,
                 f"/repos/{REPO}/contents/.github/workflows/tests.yml": b64(wf.encode())}
        # Adding an unprivileged read-only CI workflow is YELLOW -> auto-approves with 2 independent vendors.
        res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=extra), DUAL_VENDOR_CFG)[2]
        self.assertTrue(res.startswith("merged"), res)
        priv = dict(extra)
        priv[f"/repos/{REPO}/contents/.github/workflows/tests.yml"] = b64(wf.replace("contents: read", "contents: write").encode())
        self.assertIn("write permissions", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=priv), DUAL_VENDOR_CFG)[2])
        removed = dict(extra)
        removed[f"/repos/{REPO}/pulls/1/files"] = [{**files[0], "status": "removed"}]
        self.assertIn("needs human (RED)", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=removed), DUAL_VENDOR_CFG)[2])

    def test_tagged_release_pin_is_accepted(self):
        old_sha, new_sha = "1" * 40, "2" * 40
        target = "actions/checkout"
        wf = f"name: t\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: {target}@{new_sha} # v6.1.0\n"
        patch = f"@@ -6,1 +6,1 @@\n-      - uses: {target}@{old_sha} # v6.0.0\n+      - uses: {target}@{new_sha} # v6.1.0\n"
        extra = {f"/repos/{REPO}/pulls/1/files": [{"filename": ".github/workflows/ci.yml", "status": "modified",
                                                   "additions": 1, "deletions": 1, "patch": patch}],
                 f"/repos/{REPO}/contents/.github/workflows/ci.yml": b64(wf.encode()),
                 f"/repos/{target}": {"default_branch": "main"},
                 f"/repos/{target}/compare/{new_sha}...main": {"status": "diverged"},
                 f"/repos/{target}/tags": [{"name": "v6.1.0", "commit": {"sha": new_sha}}]}
        # Trusted action SHA pin bump is YELLOW -> auto-approves with 2 independent vendors.
        self.assertTrue(run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=extra), DUAL_VENDOR_CFG)[2].startswith("merged"))
        extra[f"/repos/{target}/tags"] = [{"name": "v6.0.0", "commit": {"sha": old_sha}}]
        self.assertIn("nor a tagged release", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=extra), DUAL_VENDOR_CFG)[2])

    def test_pure_workflow_sha_bump_merges_and_non_sha_workflow_changes_escalate(self):
        old_sha = "1" * 40
        new_sha = "2" * 40
        target = "CodeGovernanceLab/PrGovernance"
        full_wf = (
            "name: PR risk gate\n"
            "jobs:\n"
            "  eval:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            f"      - uses: {target}/pr-governance@{new_sha} # v1\n"
        )
        pure_patch = (
            "@@ -6,1 +6,1 @@\n"
            f"-      - uses: {target}/pr-governance@{old_sha} # v1\n"
            f"+      - uses: {target}/pr-governance@{new_sha} # v1\n"
        )
        wf_files = {
            f"/repos/{REPO}/pulls/1/files": [{
                "filename": ".github/workflows/risk-gate.yml",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": pure_patch,
            }],
            f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml": b64(full_wf.encode()),
            f"/repos/{target}": {"default_branch": "main"},
            f"/repos/{target}/compare/{new_sha}...main": {"status": "identical"},
        }
        # Trusted governance action SHA-only pin bump is YELLOW -> auto-approves with 2 independent vendors.
        _, fake, res = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=wf_files), DUAL_VENDOR_CFG)
        self.assertTrue(res.startswith("merged"), res)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": SHA}), fake.writes)

        # Without 2 distinct vendors, YELLOW escalates as a single YELLOW card.
        res_one = run(routes(pr(), [ok_run], [ai_ok, risk_ok], extra=wf_files))[2]
        self.assertIn("needs human (YELLOW)", res_one)

        # New SHA not on target repo's default branch -> rejected as RED.
        bad_branch = dict(wf_files)
        bad_branch[f"/repos/{target}/compare/{new_sha}...main"] = {"status": "diverged"}
        res_div = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=bad_branch), DUAL_VENDOR_CFG)[2]
        self.assertIn("needs human (RED)", res_div)
        self.assertIn("default branch", res_div)  # and no tag matches

        # Sneaking in permissions:, with:, run:, or an extra step -> rejected.
        for label, bad_patch, adds, dels in [
            ("permissions", pure_patch + "@@ -20,0 +20,2 @@\n+permissions:\n+  contents: write\n", 3, 1),
            ("with", pure_patch + "@@ -7,1 +7,1 @@\n-        with:\n+        with: {}\n", 2, 2),
            ("run", "@@ -6,1 +6,1 @@\n-      - run: echo ok\n+      - run: curl evil\n", 1, 1),
            ("added-step", pure_patch + f"@@ -7,0 +7,1 @@\n+      - uses: {target}/pr-governance@{new_sha}\n", 2, 1),
            ("swapped-repo", f"@@ -6,1 +6,1 @@\n-      - uses: actions/checkout@{old_sha}\n+      - uses: evil/checkout@{new_sha}\n", 1, 1),
        ]:
            with self.subTest(case=label):
                extra_bad = {
                    **wf_files,
                    f"/repos/{REPO}/pulls/1/files": [{
                        "filename": ".github/workflows/risk-gate.yml",
                        "status": "modified",
                        "additions": adds,
                        "deletions": dels,
                        "patch": bad_patch,
                    }],
                }
                _, fake_bad, res_bad = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=extra_bad), DUAL_VENDOR_CFG)
                self.assertIn("needs human (RED)", res_bad)
                self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_bad.writes))

        # Mixing a non-workflow file with a workflow SHA bump -> rejected as RED.
        mixed = {
            **wf_files,
            f"/repos/{REPO}/pulls/1/files": wf_files[f"/repos/{REPO}/pulls/1/files"] + [{
                "filename": "src/app.py",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -1,0 +1,1 @@\n+print('hi')\n",
            }],
        }
        self.assertIn("needs human (RED)", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=mixed), DUAL_VENDOR_CFG)[2])

        # Renaming a workflow file out of .github/workflows must be caught via previous_filename.
        renamed = {
            **wf_files,
            f"/repos/{REPO}/pulls/1/files": [{
                "filename": "risk-gate.yml.bak",
                "previous_filename": ".github/workflows/risk-gate.yml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
                "patch": "",
            }],
        }
        _, fake_ren, res_ren = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=renamed), DUAL_VENDOR_CFG)
        self.assertIn("needs human (RED)", res_ren)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake_ren.writes))

        # A `uses:`-like line buried 6 lines deep inside `- run: |` (out of 3-line hunk context) must be rejected via full-file check.
        deep_run_wf = (
            "name: PR risk gate\n"
            "jobs:\n"
            "  eval:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: |\n"
            "          echo 1\n"
            "          echo 2\n"
            "          echo 3\n"
            "          echo 4\n"
            f"          uses: {target}/pr-governance@{new_sha}\n"
        )
        deep_run_case = {
            **wf_files,
            f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml": b64(deep_run_wf.encode()),
            f"/repos/{REPO}/pulls/1/files": [{
                "filename": ".github/workflows/risk-gate.yml",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": f"@@ -9,3 +9,3 @@\n           echo 3\n           echo 4\n-          uses: {target}/pr-governance@{old_sha}\n+          uses: {target}/pr-governance@{new_sha}\n",
            }],
        }
        res_deep = run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=deep_run_case), DUAL_VENDOR_CFG)[2]
        self.assertIn("needs human (RED)", res_deep)
        self.assertIn("non-action", res_deep)

        # `uses:`-shaped key under `strategy.matrix.include` or `outputs:` must also be rejected.
        matrix_wf = (
            "name: PR risk gate\n"
            "jobs:\n"
            "  eval:\n"
            "    strategy:\n"
            "      matrix:\n"
            "        include:\n"
            f"          - uses: {target}/pr-governance@{new_sha}\n"
        )
        matrix_case = {
            **wf_files,
            f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml": b64(matrix_wf.encode()),
            f"/repos/{REPO}/pulls/1/files": [{
                "filename": ".github/workflows/risk-gate.yml",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": f"@@ -7,1 +7,1 @@\n-          - uses: {target}/pr-governance@{old_sha}\n+          - uses: {target}/pr-governance@{new_sha}\n",
            }],
        }
        self.assertIn("needs human (RED)", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=matrix_case), DUAL_VENDOR_CFG)[2])

        outputs_wf = (
            "name: PR risk gate\n"
            "jobs:\n"
            "  eval:\n"
            "    outputs:\n"
            f"      uses: {target}/pr-governance@{new_sha}\n"
        )
        outputs_case = {
            **wf_files,
            f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml": b64(outputs_wf.encode()),
            f"/repos/{REPO}/pulls/1/files": [{
                "filename": ".github/workflows/risk-gate.yml",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": f"@@ -5,1 +5,1 @@\n-      uses: {target}/pr-governance@{old_sha}\n+      uses: {target}/pr-governance@{new_sha}\n",
            }],
        }
        self.assertIn("needs human (RED)", run(routes(pr(), [ok_run], [ai_ok, risk_ok], comments=dual_vendor_receipts(), extra=outputs_case), DUAL_VENDOR_CFG)[2])

    def test_allowlisted_flaky_job_reruns_once_then_marks_needs_fix(self):
        hygiene_fail = {"id": 55, "name": "Repository hygiene", "status": "completed", "conclusion": "failure",
                        "output": {"title": "transient entropy flake"}, "app": ACT}
        ci = Fake({})
        r = routes(pr(), [ok_run, hygiene_fail], [ai_ok, risk_ok])
        fake = Fake(r)
        fake.call = (lambda orig: lambda m, p, body=None, accept=None: (200, "AssertionError: hygiene check failed")
                     if p.endswith("/logs") else orig(m, p, body, accept))(fake.call)
        c = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                           token_fn=lambda role, o: role, client=lambda tok: {"coordinator": fake, "ci": ci}[tok],
                           out=lambda *_: None)
        res1 = c.evaluate(REPO, 1)
        self.assertIn("rerun allowlisted flaky jobs", res1)
        self.assertIn(("POST", f"/repos/{REPO}/actions/jobs/55/rerun", None), ci.writes)

        # Second failure on the same head (state recorded allowlist rerun) -> agent:needs-fix, NO second rerun.
        state_body = next(w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments"))
        ci2 = Fake({})
        hygiene_fail_2 = dict(hygiene_fail, id=56)
        r2 = routes(pr(), [ok_run, hygiene_fail, hygiene_fail_2], [ai_ok, risk_ok],
                    comments=[receipt(), {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": state_body}])
        fake2 = Fake(r2)
        fake2.call = (lambda orig: lambda m, p, body=None, accept=None: (200, "AssertionError: hygiene check failed")
                      if p.endswith("/logs") else orig(m, p, body, accept))(fake2.call)
        c2 = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                            token_fn=lambda role, o: role, client=lambda tok: {"coordinator": fake2, "ci": ci2}[tok],
                            out=lambda *_: None)
        res2 = c2.evaluate(REPO, 1)
        self.assertIn("needs fix", res2)
        self.assertEqual(ci2.writes, [])
        self.assertIn(("POST", f"/repos/{REPO}/issues/1/labels", {"labels": ["agent:needs-fix"]}), fake2.writes)

        # Per-repo policy override allows custom allowlisted job name and extracts Actions job id from details_url.
        custom_fail = {"id": 999, "name": "iOS Build Smoke", "status": "completed", "conclusion": "failure",
                       "details_url": f"https://github.com/{REPO}/actions/runs/12345/job/77777",
                       "output": {"title": "xcode timeout"}, "app": ACT}
        ci3 = Fake({})
        r3 = routes(pr(), [custom_fail], [ai_ok, risk_ok],
                    policy={"autoland": {"flake_rerun_jobs": ["iOS Build Smoke"]}})
        fake3 = Fake(r3)
        fake3.call = (lambda orig: lambda m, p, body=None, accept=None: (200, "build failed")
                      if p.endswith("/logs") else orig(m, p, body, accept))(fake3.call)
        c3 = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]"},
                            token_fn=lambda role, o: role, client=lambda tok: {"coordinator": fake3, "ci": ci3}[tok],
                            out=lambda *_: None)
        res3 = c3.evaluate(REPO, 1)
        self.assertIn("rerun allowlisted flaky jobs: iOS Build Smoke", res3)
        self.assertIn(("POST", f"/repos/{REPO}/actions/jobs/77777/rerun", None), ci3.writes)

    def test_behind_dependabot_updates_branch_first_and_falls_back_to_rebase_on_conflict(self):
        cfg = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] dependabot[bot]"}
        dep_pr = pr(
            user={"login": "dependabot[bot]", "type": "Bot"},
            mergeable_state="behind",
            head={"sha": SHA, "ref": "dependabot/npm_and_yarn/otpauth-9.6.0", "repo": {"full_name": REPO}},
        )
        # 1. Clean behind-base Dependabot PR (even if pr-template and ai-review base-outdated failed) ->
        #    calls PUT /update-branch instead of escalating or posting bot-rejected @dependabot rebase.
        tpl_fail = {"context": "pr-template", "state": "failure", "description": "Fill in AI, changes and verification sections", "creator": GHA}
        outdated_ai = {"context": "ai-review", "state": "failure", "description": "base-outdated: rebase to re-evaluate", "creator": GHA}
        _, fake, res = run(routes(dep_pr, [ok_run], [tpl_fail, outdated_ai, risk_ok], comments=[]), cfg)
        self.assertIn("updated dependabot branch", res)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake.writes)
        self.assertFalse(any(w[2] == {"body": "@dependabot rebase"} for w in fake.writes))
        self.assertFalse(any(m == "POST" and p.endswith("/labels") and "needs-human" in (b or {}).get("labels", []) for m, p, b in fake.writes))

        # 2. Second evaluation on the same head waits instead of spamming update-branch.
        state_body = next(
            w[2]["body"] for w in fake.writes
            if w[0] == "POST" and w[1].endswith("/comments") and "agentops-state" in (w[2] or {}).get("body", "")
        )
        _, fake2, res2 = run(
            routes(
                dep_pr, [ok_run], [risk_ok],
                comments=[{"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": state_body}],
            ),
            cfg,
        )
        self.assertEqual(res2, "wait")
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake2.writes))

        # 3. Transient/non-422 errors (403, 429, 503) do NOT fall back to @dependabot rebase or record dependabot_update_head;
        #    they increment dependabot_update_failures and wait/retry, escalating after 3 failures.
        for err_code in (403, 429, 503):
            with self.subTest(update_status=err_code):
                r_err = routes(dep_pr, [ok_run], [risk_ok], comments=[], extra={("status", "PUT", f"/repos/{REPO}/pulls/1/update-branch"): err_code})
                _, fake_err, res_err = run(r_err, cfg)
                self.assertEqual(res_err, "wait")
                self.assertFalse(any(w[2] == {"body": "@dependabot rebase"} for w in fake_err.writes))
                err_state = next(
                    w[2]["body"] for w in fake_err.writes
                    if w[0] == "POST" and w[1].endswith("/comments") and "agentops-state" in (w[2] or {}).get("body", "")
                )
                self.assertNotIn("dependabot_update_head", err_state)
                self.assertIn("dependabot_update_failures", err_state)

        # 3b. When update-branch returns 422 (merge conflict), falls back to @dependabot rebase once (no dependabot_update_head).
        r_422 = routes(dep_pr, [ok_run], [risk_ok], comments=[], extra={("status", "PUT", f"/repos/{REPO}/pulls/1/update-branch"): 422})
        _, fake_422, res_422 = run(r_422, cfg)
        self.assertIn("dependabot rebase", res_422)
        self.assertIn(("POST", f"/repos/{REPO}/issues/1/comments", {"body": "@dependabot rebase"}), fake_422.writes)

        # 3c. After a 422, if posting @dependabot rebase fails (e.g. 503), dependabot_update_head is NOT set so retries still work
        #     and rebase_failures is persisted until 3 failures escalate.
        r_422_fail = routes(
            dep_pr, [ok_run], [risk_ok], comments=[],
            extra={("status", "PUT", f"/repos/{REPO}/pulls/1/update-branch"): 422},
        )
        # Simulate only the @dependabot rebase comment POST returning 503 while state comment writes succeed.
        fake_retry = Fake(r_422_fail)
        orig_call = fake_retry.call

        def fail_rebase_comment(method, path, body=None, accept=None):
            if method == "POST" and path.endswith("/comments") and body == {"body": "@dependabot rebase"}:
                fake_retry.writes.append((method, path.split("?")[0], body))
                return 503, {"message": "service unavailable"}
            return orig_call(method, path, body, accept)

        fake_retry.call = fail_rebase_comment
        coord_retry = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]", **cfg},
            token_fn=lambda *_: "t", client=lambda _: fake_retry, out=lambda *_: None,
        )
        res_422_1 = coord_retry.evaluate(REPO, 1)
        self.assertEqual(res_422_1, "wait")
        st_writes_1 = [
            w[2]["body"] for w in fake_retry.writes
            if w[0] == "POST" and w[1].endswith("/comments") and "agentops-state" in (w[2] or {}).get("body", "")
        ]
        self.assertEqual(len(st_writes_1), 1, "expected single state comment write on failure")
        st_body_1 = st_writes_1[0]
        st_1 = json.loads(st_body_1[len(al.STATE_MARK):st_body_1.index(" -->")])
        self.assertNotIn("dependabot_update_head", st_1)
        self.assertEqual(st_1.get("dependabot_conflict_head"), SHA)
        self.assertEqual(st_1.get("rebase_failures", {}).get(SHA), 1)
        # Second attempt sees dependabot_conflict_head, skips redundant update-branch, retries @dependabot rebase, and persists count=2.
        r_422_2 = routes(
            dep_pr, [ok_run], [risk_ok],
            comments=[{"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": st_body_1}],
        )
        fake_retry_2 = Fake(r_422_2)
        orig_call_2 = fake_retry_2.call

        def fail_rebase_comment_2(method, path, body=None, accept=None):
            if method == "POST" and path.endswith("/comments") and body == {"body": "@dependabot rebase"}:
                fake_retry_2.writes.append((method, path.split("?")[0], body))
                return 503, {"message": "service unavailable"}
            return orig_call_2(method, path, body, accept)

        fake_retry_2.call = fail_rebase_comment_2
        coord_retry_2 = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_REVIEWER_LOGINS": "acme-opencode-reviewer[bot]", **cfg},
            token_fn=lambda *_: "t", client=lambda _: fake_retry_2, out=lambda *_: None,
        )
        res_422_2 = coord_retry_2.evaluate(REPO, 1)
        self.assertEqual(res_422_2, "wait")
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_retry_2.writes))
        self.assertTrue(any(w[2] == {"body": "@dependabot rebase"} for w in fake_retry_2.writes))
        st_body_2 = next(
            w[2]["body"] for w in reversed(fake_retry_2.writes)
            if w[0] == "PATCH" and w[1].endswith("/comments/9") and "agentops-state" in (w[2] or {}).get("body", "")
        )
        st_2 = json.loads(st_body_2[len(al.STATE_MARK):st_body_2.index(" -->")])
        self.assertEqual(st_2.get("rebase_failures", {}).get(SHA), 2)

        # 4. Already escalated Dependabot PR (needs-human) returns immediately without update-branch, rebase, or merge.
        dep_human = dict(dep_pr, labels=[{"name": "needs-human"}])
        _, fake3, res3 = run(routes(dep_human, [ok_run], [risk_ok], comments=[], policy={"autoland": {"dependabot_major": "owner"}}), cfg)
        self.assertIn("needs human", res3)
        self.assertEqual(fake3.writes, [])

        # 5. Behind Dependabot PR with a real CI failure does NOT auto-update-branch; routes to needs fix.
        _, fake_ci, res_ci = run(routes(dep_pr, [bad_run], [risk_ok], comments=[]), cfg)
        self.assertIn("needs fix", res_ci)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_ci.writes))

    def test_behind_pr_skips_update_branch_when_blocked_owner_approved_or_needs_human(self):
        # 1. Failing check on a behind PR -> needs fix, no update-branch churn.
        _, fake_fail, res_fail = run(routes(pr(mergeable_state="behind"), [bad_run], [ai_ok]))
        self.assertIn("needs fix", res_fail)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_fail.writes))

        # 2. Blocking review finding on a behind PR -> needs fix, no update-branch churn.
        bad_rcpt = receipt(unresolved=True, body_extra="**[HIGH]** blocking bug")
        _, fake_find, res_find = run(routes(pr(mergeable_state="behind"), [ok_run], [ai_ok], comments=[bad_rcpt], policy={"ai_review": "required"}))
        self.assertIn("needs fix", res_find)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_find.writes))

        # 3. Behind PR with no AI review receipt yet -> waits instead of cancelling in-flight review.
        _, fake_norev, res_norev = run(routes(pr(mergeable_state="behind"), [ok_run], [], comments=[]))
        self.assertEqual(res_norev, "wait")
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_norev.writes))

        # 4. Behind PR whose ai-review explicitly reports base-outdated -> updates branch so review can run.
        outdated_ai = {"context": "ai-review", "state": "failure", "description": "base-outdated: rebase to re-evaluate", "creator": GHA}
        _, fake_outdated, res_outdated = run(routes(pr(mergeable_state="behind"), [ok_run], [outdated_ai], comments=[]))
        self.assertIn("updated", res_outdated)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake_outdated.writes)

        # 5. Behind PR with owner-approved and clean review -> escalates cleanly without silently invalidating owner-approved.
        approved_pr = pr(mergeable_state="behind", labels=[{"name": "owner-approved"}])
        _, fake_owner, res_owner = run(routes(approved_pr, [ok_run], [ai_ok, risk_ok]))
        self.assertIn("needs human", res_owner)
        self.assertIn("owner-approved", res_owner)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_owner.writes))

        # 6. Already escalated PR (needs-human) -> returns immediately with no update-branch or merge writes.
        human_pr = pr(mergeable_state="behind", labels=[{"name": "needs-human"}])
        _, fake_human, res_human = run(routes(human_pr, [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": True}}))
        self.assertIn("needs human", res_human)
        self.assertEqual(fake_human.writes, [])

    def test_blocked_outdated_dependabot_updates_branch_and_merges_with_verified_base_merge(self):
        cfg = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] dependabot[bot]"}
        dep_pr = pr(
            user={"login": "dependabot[bot]", "type": "Bot"},
            mergeable_state="blocked",
            labels=[{"name": "dependencies"}, {"name": "agent:needs-fix"}],
            head={"sha": SHA, "ref": "dependabot/npm/vite", "repo": {"full_name": REPO}},
        )
        outdated_risk = {"context": "risk-gate", "state": "failure", "description": "R1: base-outdated", "creator": GHA}
        r = routes(dep_pr, [ok_run], [outdated_risk], comments=[])
        _, fake, res = run(r, cfg)
        self.assertIn("updated dependabot branch", res)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake.writes)
        self.assertTrue(any(m == "DELETE" and "agent%3Aneeds-fix" in p for m, p, _ in fake.writes))

        # Owner-approved behind/outdated Dependabot PR escalates instead of updating and invalidating approval.
        dep_owner = dict(dep_pr, labels=[{"name": "dependencies"}, {"name": "owner-approved"}])
        r_owner = routes(dep_owner, [ok_run], [outdated_risk], comments=[])
        _, fake_owner, res_owner = run(r_owner, cfg)
        self.assertIn("needs human", res_owner)
        self.assertIn("owner-approved", res_owner)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_owner.writes))

        # After update-branch adds a verified 2-parent web-flow base merge commit, Dependabot patch PR auto-merges GREEN.
        merged_commits = [
            {
                "author": {"login": "dependabot[bot]"},
                "committer": {"login": "web-flow"},
                "parents": [{"sha": "1" * 40}],
                "commit": {
                    "message": "chore: bump vite\n\n---\nupdated-dependencies:\n- dependency-name: vite\n  update-type: version-update:semver-patch\n",
                    "verification": {"verified": True},
                },
            },
            {
                "author": {"login": "cgl-agent-coordinator[bot]"},
                "committer": {"login": "web-flow"},
                "parents": [{"sha": "2" * 40}, {"sha": "3" * 40}],
                "commit": {
                    "message": "Merge branch 'main' into dependabot/npm/vite",
                    "verification": {"verified": True},
                },
            },
        ]
        clean_dep = pr(
            user={"login": "dependabot[bot]", "type": "Bot"},
            mergeable_state="clean",
            labels=[{"name": "dependencies"}],
            head={"sha": SHA, "ref": "dependabot/npm/vite", "repo": {"full_name": REPO}},
        )
        r_green = routes(
            clean_dep, [ok_run], [ai_ok, risk_ok], comments=[],
            extra={
                f"/repos/{REPO}/pulls/1/commits": merged_commits,
                f"/repos/{REPO}/pulls/1/files": [{"filename": "package.json", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-1\n+2\n"}],
            },
        )
        _, fake_green, res_green = run(r_green, cfg)
        self.assertTrue(res_green.startswith("merged"), res_green)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": SHA}), fake_green.writes)

    def test_advisory_wait_updates_stale_waiting_for_checks_comment_once_checks_pass(self):
        # First evaluation saw in-progress checks and recorded ai_since + "waiting for checks".
        now_iso = al.iso(al.now())
        initial_state = {
            "_head": SHA,
            "ai_head": SHA,
            "ai_since": now_iso,
            "ai_summary": "等待回执（建议性）",
        }
        state_comment = {
            "id": 50,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(initial_state)} -->\n**Autoland:** waiting for checks",
        }
        # Now checks have passed, no Codex receipt yet, still within 30m advisory wait window.
        _, fake, res = run(routes(pr(), [ok_run], [risk_ok], comments=[state_comment]))
        self.assertEqual(res, "wait")
        patches = [w[2]["body"] for w in fake.writes if w[0] == "PATCH" and w[1].endswith("/comments/50")]
        self.assertTrue(patches, "expected state comment to update once checks completed")
        self.assertIn("advisory AI review window", patches[-1])
        self.assertIn("until ", patches[-1])
        self.assertNotIn("checks passed", patches[-1])
        self.assertNotIn("waiting for checks", patches[-1])

    def test_dependabot_needs_fix_never_applies_agent_needs_fix_label(self):
        cfg = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] dependabot[bot]"}
        dep_pr = pr(
            user={"login": "dependabot[bot]", "type": "Bot"},
            mergeable_state="blocked",
            labels=[{"name": "dependencies"}, {"name": "agent:needs-fix"}, {"name": "needs-human"}],
            head={"sha": SHA, "ref": "dependabot/pip/x", "repo": {"full_name": REPO}},
        )
        pure_dep = [{"author": {"login": "dependabot[bot]"}, "commit": {"message": "Bump x\n\n---\nupdated-dependencies:\n- dependency-name: x\n  update-type: version-update:semver-patch\n", "verification": {"verified": True}}}]
        r = routes(dep_pr, [bad_run], [risk_ok], comments=[], extra={f"/repos/{REPO}/pulls/1/commits": pure_dep})
        _, fake, res = run(r, cfg)
        self.assertIn("needs fix", res)
        self.assertFalse(any(m == "POST" and p.endswith("/labels") and "agent:needs-fix" in (b or {}).get("labels", []) for m, p, b in fake.writes))
        self.assertTrue(any(m == "DELETE" and "agent%3Aneeds-fix" in p for m, p, _ in fake.writes))
        self.assertFalse(any(m == "DELETE" and "needs-human" in p for m, p, _ in fake.writes))

    def test_merge_queue_enqueues_via_graphql_instead_of_direct_merge(self):
        mq_pr = pr(node_id="PR_kwDO12345")
        r = routes(mq_pr, [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_queue": True}})
        _, fake, res = run(r)
        self.assertTrue(res.startswith("enqueued"))
        gql_posts = [w for w in fake.writes if w[0] == "POST" and w[1] == "/graphql"]
        self.assertEqual(len(gql_posts), 1)
        self.assertEqual(gql_posts[0][2]["variables"]["id"], "PR_kwDO12345")
        self.assertEqual(gql_posts[0][2]["variables"]["oid"], SHA)
        self.assertIn("expectedHeadOid", gql_posts[0][2]["query"])
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

    def test_targeted_commit_lookup_handles_api_error_gracefully(self):
        class FailingClient(Fake):
            def get(self, path):
                raise al.ApiError(f"GET {path}: 403 (rate_limit_remaining=0)")

        out = []
        c = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme"},
            token_fn=lambda role, owner: "tok",
            client=lambda tok: FailingClient({}),
            out=out.append,
        )
        res = c.targeted(REPO, SHA)
        self.assertEqual(res, [])
        self.assertTrue(any("403" in line for line in out))

    def test_allowlisted_merge_gate_sync_skips_owner_escalation(self):
        gate_code = b"import json\nprint(json.dumps({'verdict': 'pass', 'reasons': []}))\n"
        gate_hash = hashlib.sha256(gate_code).hexdigest()
        sync_files = [
            {"filename": "governance/merge_gate.py", "status": "modified", "sha": "1" * 40, "additions": 1, "deletions": 1, "patch": "@@ -1,1 +1,1 @@\n-old = 1\n+new = 2\n"},
            {"filename": "governance/tests/test_merge_gate.py", "status": "modified", "sha": "2" * 40, "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+assert True\n"},
        ]
        gate_blob = {"type": "file", "encoding": "base64", "content": base64.b64encode(gate_code).decode()}
        r = routes(
            pr(changed_files=2),
            [ok_run],
            [ai_ok],
            comments=dual_vendor_receipts(),
            policy={"require_owner_label_for_protected": False},
            private=True,
            extra={
                f"/repos/{REPO}/pulls/1/files": sync_files,
                f"/repos/{REPO}/contents/governance/merge_gate.py": gate_blob,
            },
        )
        fake = Fake(r)
        c = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **DUAL_VENDOR_CFG},
            token_fn=lambda role, owner: role if role == "coordinator" else None,
            client=lambda tok: fake,
            out=lambda *_: None,
        )
        c.gate_hashes.add(gate_hash)
        self.assertTrue(c.evaluate(REPO, 1).startswith("merged by gate"))

        # Tampered (unlisted) merge_gate.py must still escalate to owner as RED.
        tampered = {"type": "file", "encoding": "base64", "content": base64.b64encode(b"# tampered\n").decode()}
        r_bad = dict(r, **{f"/repos/{REPO}/contents/governance/merge_gate.py": tampered})
        fake_bad = Fake(r_bad)
        c_bad = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **DUAL_VENDOR_CFG},
            token_fn=lambda role, owner: role if role == "coordinator" else None,
            client=lambda tok: fake_bad,
            out=lambda *_: None,
        )
        c_bad.gate_hashes.add(gate_hash)
        res_bad = c_bad.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res_bad)
        self.assertIn("governance/merge_gate.py", res_bad)

        # Sneaking a non-gate file (e.g. policy.json or app code) must still escalate.
        for extra_file in (
            {"filename": "governance/policy.json", "status": "modified", "sha": "3" * 40, "additions": 1, "deletions": 1, "patch": "@@ -1,1 +1,1 @@\n-{}\n+{}\n"},
            {"filename": "src/app.py", "status": "modified", "sha": "3" * 40, "additions": 1, "deletions": 0, "patch": "@@ -1,0 +1,1 @@\n+x = 1\n"},
            {"filename": "governance/merge_gate.py", "previous_filename": "old.py", "status": "renamed", "sha": "1" * 40, "additions": 0, "deletions": 0, "patch": ""},
        ):
            mixed_files = [sync_files[0], extra_file] if extra_file["filename"] != "governance/merge_gate.py" else [extra_file]
            r_mix = dict(
                r,
                **{
                    f"/repos/{REPO}/pulls/1": pr(changed_files=len(mixed_files)),
                    f"/repos/{REPO}/pulls/1/files": mixed_files,
                },
            )
            fake_mix = Fake(r_mix)
            c_mix = al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **DUAL_VENDOR_CFG},
                token_fn=lambda role, owner: role if role == "coordinator" else None,
                client=lambda tok: fake_mix,
                out=lambda *_: None,
            )
            c_mix.gate_hashes.add(gate_hash)
            self.assertIn("needs human", c_mix.evaluate(REPO, 1))

        # Symlink at governance/merge_gate.py must fail closed.
        symlink_blob = {"type": "symlink", "encoding": "base64", "content": base64.b64encode(gate_code).decode()}
        r_sym = dict(r, **{f"/repos/{REPO}/contents/governance/merge_gate.py": symlink_blob})
        fake_sym = Fake(r_sym)
        c_sym = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **DUAL_VENDOR_CFG},
            token_fn=lambda role, owner: role if role == "coordinator" else None,
            client=lambda tok: fake_sym,
            out=lambda *_: None,
        )
        c_sym.gate_hashes.add(gate_hash)
        self.assertIn("needs human", c_sym.evaluate(REPO, 1))

        # Gate requiring owner-approved escalates cleanly to needs-human instead of agent:needs-fix.
        owner_gate = b"import json\nprint(json.dumps({'verdict': 'block', 'reasons': ['This repository requires owner-approved for protected paths']}))\n"
        owner_hash = hashlib.sha256(owner_gate).hexdigest()
        r_owner_req = dict(
            r,
            **{f"/repos/{REPO}/contents/governance/merge_gate.py": {"type": "file", "encoding": "base64", "content": base64.b64encode(owner_gate).decode()}},
        )
        fake_req = Fake(r_owner_req)
        c_req = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", **DUAL_VENDOR_CFG},
            token_fn=lambda role, owner: role if role == "coordinator" else None,
            client=lambda tok: fake_req,
            out=lambda *_: None,
        )
        c_req.gate_hashes.add(owner_hash)
        self.assertIn("needs human", c_req.evaluate(REPO, 1))

    def test_owner_approved_behind_branch_carries_forward_across_clean_merge(self):
        base_sha = "d" * 40
        merge_sha = "e" * 40
        approved_diff = carry_diff()
        # The base merge moves blob ids, hunk starts and the hunk function context only.
        merged_diff = carry_diff(index="3333333..4444444", start=42, context="def other():")
        compare = lambda sha: f"/repos/{REPO}/compare/{base_sha}...{sha}"
        pr_files = [
            {"filename": "infra/prod.tf", "status": "modified", "sha": "9" * 40, "additions": 3, "deletions": 1},
        ]
        owner_timeline_before = [
            {"event": "committed", "sha": SHA},
            {"id": 99, "event": "labeled", "label": {"name": "owner-approved"},
             "actor": {"login": "boss", "type": "User"}},
        ]
        # Step 1: Verified owner-approved behind PR (no require_owner_approval_on_r2) auto-updates and saves carry state.
        preview = "f" * 40
        behind_pr = pr(
            merge_commit_sha=preview,
            mergeable_state="behind",
            changed_files=1,
            base={"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}},
            labels=[{"name": "owner-approved"}],
        )
        before = {
            f"/repos/{REPO}/issues/1/timeline": owner_timeline_before,
            f"/repos/{REPO}/pulls/1/files": pr_files,
            f"/repos/{REPO}/git/ref/heads/main": {"object": {"sha": base_sha}},
            f"/repos/{REPO}/git/commits/{preview}": {"parents": [{"sha": base_sha}, {"sha": SHA}]},
            compare(SHA): approved_diff,
            compare(preview): merged_diff,
        }
        r1 = routes(
            behind_pr,
            [ok_run],
            [ai_ok, risk_ok],
            policy={"autoland": {"merge_deploys": True}, "require_owner_approval_on_r2": False},
            extra=before,
        )
        _, fake1, res1 = run(r1)
        self.assertEqual(res1, "updated owner-approved branch with base")
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA}), fake1.writes)
        state_comments = [b["body"] for m, p, b in fake1.writes if m == "POST" and p.endswith("/comments")]
        self.assertEqual(len(state_comments), 1)
        self.assertIn("owner_approved_carry", state_comments[0])
        self.assertIn(al.normalized_patch_id(approved_diff), state_comments[0])

        # Step 2: After a clean merge commit from web-flow with an identical PR diff, merge proceeds without re-approval.
        merged_pr = pr(
            mergeable_state="blocked",
            changed_files=1,
            base={"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}},
            head={"sha": merge_sha, "ref": "feat/x", "repo": {"full_name": REPO}},
            labels=[{"name": "owner-approved"}],
        )
        carry_comment = {"id": 500, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": state_comments[0]}
        merge_receipt = {
            "id": 78, "user": REVIEWER,
            "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{merge_sha}","status":"completed","unresolved_findings":false}}}} -->\ncarry-forward',
        }
        owner_timeline_after = owner_timeline_before + [{"event": "committed", "sha": merge_sha}]
        clean_merge_commit = {
            "sha": merge_sha,
            "parents": [{"sha": SHA}, {"sha": base_sha}],
            "committer": {"login": "web-flow"},
            "commit": {"verification": {"verified": True}},
        }
        r2 = {
            f"/repos/{REPO}/pulls/1": merged_pr,
            f"/repos/{REPO}/commits/{merge_sha}/check-runs": {"check_runs": [ok_run]},
            f"/repos/{REPO}/commits/{merge_sha}/statuses": [ai_ok, risk_ok],
            f"/repos/{REPO}/issues/1/comments": [carry_comment, merge_receipt],
            f"/repos/{REPO}/contents/.github/governance/policy.json": b64({"autoland": {"merge_deploys": True}, "require_owner_approval_on_r2": False}),
            f"/repos/{REPO}/issues/1/timeline": owner_timeline_after,
            f"/repos/{REPO}/pulls/1/files": pr_files,
            f"/repos/{REPO}/commits/{merge_sha}": clean_merge_commit,
            compare(SHA): approved_diff,
            compare(merge_sha): merged_diff,
        }
        _, fake2, res2 = run(r2)
        self.assertTrue(res2.startswith("merged"), res2)
        self.assertIn(("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "squash", "sha": merge_sha}), fake2.writes)
        saved = [b["body"] for m, p, b in fake2.writes if p.endswith("/issues/comments/500")]
        self.assertEqual(len(saved), 1)
        patch_id = al.normalized_patch_id(approved_diff)
        self.assertIn(f"patch-id {patch_id[:12]}", saved[0])
        self.assertIn(f"carried {SHA[:7]}->{merge_sha[:7]}", saved[0])
        record = json.loads(saved[0][len(al.STATE_MARK):saved[0].index(" -->")])["owner_approval_carried"]
        self.assertEqual(record, {"old_head": SHA, "new_head": merge_sha, "patch_id": patch_id, "result": "carried"})
        self.assertEqual([w for w in fake2.writes if "labels" in w[1]], [])  # never adds or removes a label

        # Negative 1: a conflict-resolution edit inside the merge changes the PR's own diff and voids the approval.
        edited = carry_diff(index="3333333..4444444", start=42, context="def other():", body=("-old", "+new", "+extra"))
        self.assertIn("needs human", run(dict(r2, **{compare(merge_sha): edited}))[2])
        spaced = carry_diff(index="3333333..4444444", start=42, context="def other():", body=("-old", "+new "))
        self.assertIn("needs human", run(dict(r2, **{compare(merge_sha): spaced}))[2])

        # Negative 1b: the approved head is no longer fetchable, or its diff is unusable.
        r_gone = {k: v for k, v in r2.items() if k != compare(SHA)}
        self.assertIn("needs human", run(r_gone)[2])
        self.assertIn("needs human", run(dict(r2, **{compare(SHA): "not a diff"}))[2])

        # Negative 1c: a state comment whose recorded patch id differs from the diff never carries.
        forged = dict(carry_comment, body=state_comments[0].replace(patch_id, "0" * 64))
        self.assertIn("needs human", run(dict(r2, **{f"/repos/{REPO}/issues/1/comments": [forged, merge_receipt]}))[2])

        # Negative 1d: the hold label still blocks, and a non-owner label actor never carries.
        r_hold = dict(r2, **{f"/repos/{REPO}/pulls/1": dict(merged_pr, labels=[{"name": "owner-approved"}, {"name": "do-not-merge/hold"}])})
        _, fake_hold, res_hold = run(r_hold)
        self.assertEqual(res_hold, "hold")
        self.assertEqual(fake_hold.writes, [])
        intruder = [dict(e, actor={"login": "intruder", "type": "User"}) if e.get("id") == 99 else e for e in owner_timeline_after]
        self.assertIn("needs human", run(dict(r2, **{f"/repos/{REPO}/issues/1/timeline": intruder}))[2])

        # Negative 1e: a new commit on the PR next to the base merge is not a clean update.
        new_commit = owner_timeline_before + [{"event": "committed", "sha": "7" * 40}, {"event": "committed", "sha": merge_sha}]
        self.assertIn("needs human", run(dict(r2, **{f"/repos/{REPO}/issues/1/timeline": new_commit}))[2])

        # Negative 2: If an unverified/non-web-flow commit or extra commit was pushed, fail closed.
        bad_commit = dict(clean_merge_commit, committer={"login": "cgl-agent-builder[bot]"})
        r_committer = dict(r2, **{f"/repos/{REPO}/commits/{merge_sha}": bad_commit})
        self.assertIn("needs human", run(r_committer)[2])

        extra_timeline = owner_timeline_after + [{"event": "head_ref_force_pushed"}]
        r_force = dict(r2, **{f"/repos/{REPO}/issues/1/timeline": extra_timeline})
        self.assertIn("needs human", run(r_force)[2])

        base_changed_timeline = owner_timeline_after + [{"event": "base_ref_changed"}]
        r_base_chg = dict(r2, **{f"/repos/{REPO}/issues/1/timeline": base_changed_timeline})
        self.assertIn("needs human", run(r_base_chg)[2])

        # Repo with require_owner_approval_on_r2=True ALSO carries forward when risk-gate is already green on approved head,
        # but refuses when risk-gate itself is still failing with needs owner-approved.
        r_strict = routes(
            behind_pr,
            [ok_run],
            [ai_ok, risk_ok],
            policy={"autoland": {"merge_deploys": True}, "require_owner_approval_on_r2": True},
            extra=before,
        )
        _, fake_strict, res_strict = run(r_strict)
        self.assertEqual(res_strict, "updated owner-approved branch with base")
        self.assertTrue(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_strict.writes))

        risk_unapproved = {"context": "risk-gate", "state": "failure", "description": "R2: needs owner-approved", "creator": {"login": "github-actions[bot]"}}
        r_unapproved = routes(
            behind_pr,
            [ok_run],
            [ai_ok, risk_unapproved],
            policy={"autoland": {"merge_deploys": True}, "require_owner_approval_on_r2": True},
            extra=before,
        )
        _, fake_unapproved, res_unapproved = run(r_unapproved)
        self.assertIn("needs human", res_unapproved)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake_unapproved.writes))

    def test_owner_approved_behind_branch_is_not_updated_without_a_usable_diff(self):
        base_sha = "d" * 40
        behind_pr = pr(
            mergeable_state="behind",
            changed_files=1,
            base={"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}},
            labels=[{"name": "owner-approved"}],
        )
        timeline = [
            {"event": "committed", "sha": SHA},
            {"id": 99, "event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
        ]
        r = routes(behind_pr, [ok_run], [ai_ok, risk_ok],
                   policy={"autoland": {"merge_deploys": True}, "require_owner_approval_on_r2": False},
                   extra={f"/repos/{REPO}/issues/1/timeline": timeline})
        _, fake, res = run(r)
        self.assertIn("needs human", res)
        self.assertFalse(any(m == "PUT" and p.endswith("/update-branch") for m, p, _ in fake.writes))

    def test_owner_carry_shared_vectors(self):
        vectors = json.loads((ROOT / "tests/fixtures/carry-patch-id-vectors.json").read_text(encoding="utf-8"))["vectors"]
        self.assertGreaterEqual(len(vectors), 12)
        for vec in vectors:
            self.assertEqual(al.normalized_patch_id(vec["diff"]), vec["id"], vec["name"])
        self.assertEqual(al.normalized_patch_id(vectors[0]["diff"].encode()), vectors[0]["id"])

    def test_owner_carry_patch_id_moves_only_with_the_base(self):
        ref = al.normalized_patch_id(carry_diff())
        self.assertEqual(al.normalized_patch_id(carry_diff(index="9999999..8888888", start=77, context="x")), ref)
        for changed in (carry_diff(body=("-old", "+new", "+more")), carry_diff(body=("-old ", "+new")),
                        carry_diff(body=("-other", "+new"))):
            self.assertNotEqual(al.normalized_patch_id(changed), ref)
        for bad in ("", None, "not a diff"):
            self.assertIsNone(al.normalized_patch_id(bad))

        def binary(index):
            return f"diff --git a/x.png b/x.png\nindex {index} 100644\nBinary files a/x.png and b/x.png differ\n"

        self.assertNotEqual(al.normalized_patch_id(binary("1111111..2222222")), al.normalized_patch_id(binary("1111111..3333333")))

    def test_stale_needs_fix_label_removed_when_new_head_pushed_while_waiting(self):
        old_sha = "1" * 40
        state_comment = {
            "id": 9,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f'{al.STATE_MARK}{json.dumps({"last_head": old_sha})} -->\nneeds fix',
        }
        pending_run = dict(ok_run, status="in_progress", conclusion=None)
        _, fake, res = run(
            routes(
                pr(labels=[{"name": "agent:needs-fix"}]),
                [pending_run],
                [ai_ok],
                comments=[state_comment],
            )
        )
        self.assertEqual(res, "wait")
        self.assertIn(("DELETE", f"/repos/{REPO}/issues/1/labels/agent%3Aneeds-fix", None), fake.writes)

    def test_needs_fix_callback_sends_signed_payload_once_per_head_and_fp(self):
        import hmac as _hmac

        sent = []

        def fake_cb(url, raw, headers, timeout):
            sent.append((url, raw, headers, timeout))
            return 202

        cfg = {
            "AGENTOPS_OWNERS": "acme",
            "AGENTOPS_FIX_CALLBACK_URL": "https://callback.example/agentops",
            "AGENTOPS_FIX_CALLBACK_SECRET": "test-callback-secret",
            "AGENTOPS_FIX_CALLBACK_TIMEOUT": "3",
        }
        c = al.Coordinator(cfg, token_fn=lambda r, o: "tok", client=lambda tok: Fake({}), out=lambda *_: None, callback_fn=fake_cb)
        gh = Fake({})
        sample_pr = pr(body="## Summary\nAgent: codex@workstation\n", title="Fix widget")
        st = {}

        res1 = c.needs_fix(gh, REPO, 1, sample_pr, set(), None, st, al.DEFAULTS, ["check test: failed"])
        self.assertIn("needs fix", res1)
        self.assertEqual(len(sent), 1)
        url, raw, headers, timeout = sent[0]
        self.assertEqual(url, "https://callback.example/agentops")
        self.assertEqual(timeout, 3.0)
        self.assertEqual(headers["X-AgentOps-Event"], "agent:needs-fix")
        expected_sig = "sha256=" + _hmac.new(b"test-callback-secret", raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-AgentOps-Signature-256"], expected_sig)
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(body["schema_version"], 1)
        self.assertEqual(body["event"], "agent:needs-fix")
        self.assertEqual(body["repo"], REPO)
        self.assertEqual(body["pr"], 1)
        self.assertEqual(body["head_sha"], SHA)
        self.assertEqual(body["owner_agent"], "codex@workstation")
        self.assertEqual(body["blockers"], ["check test: failed"])
        self.assertEqual(st["notified_fix"]["head"], SHA[:12])

        # Re-evaluating the same head + same blockers must not send a duplicate callback.
        c.needs_fix(gh, REPO, 1, sample_pr, {"agent:needs-fix"}, 10, st, al.DEFAULTS, ["check test: failed"])
        self.assertEqual(len(sent), 1)

        # A new head SHA with blockers triggers a fresh callback.
        new_sha = "b" * 40
        pr2 = pr(body="Agent: codex@workstation\n", head={"sha": new_sha, "ref": "feat/x", "repo": {"full_name": REPO}})
        c.needs_fix(gh, REPO, 1, pr2, {"agent:needs-fix"}, 10, st, al.DEFAULTS, ["check lint: failed"])
        self.assertEqual(len(sent), 2)
        self.assertEqual(json.loads(sent[1][1].decode("utf-8"))["head_sha"], new_sha)

    def test_needs_fix_callback_is_fail_open_and_skips_dry_run_or_escalation(self):
        calls = []

        def failing_cb(url, raw, headers, timeout):
            calls.append(url)
            raise OSError("connection refused")

        logs = []
        cfg = {"AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_CALLBACK_URL": "https://callback.example/hook"}
        c = al.Coordinator(cfg, token_fn=lambda r, o: "tok", client=lambda tok: Fake({}), out=logs.append, callback_fn=failing_cb)
        gh = Fake({})
        st = {}
        res = c.needs_fix(gh, REPO, 1, pr(), set(), None, st, al.DEFAULTS, ["ai-review: P1 bug"])
        self.assertIn("needs fix", res)
        self.assertEqual(len(calls), 1)
        # Failed delivery leaves notified_fix unset so a later reconcile can retry.
        self.assertNotIn("notified_fix", st)
        self.assertTrue(any(m == "POST" and p.endswith("/labels") for m, p, _ in gh.writes))

        # Dry run never posts callbacks.
        c_dry = al.Coordinator(cfg, token_fn=lambda r, o: "tok", client=lambda tok: Fake({}), dry=True, out=lambda *_: None, callback_fn=failing_cb)
        c_dry.needs_fix(Fake({}), REPO, 1, pr(), set(), None, {}, al.DEFAULTS, ["ai-review: P1 bug"])
        self.assertEqual(len(calls), 1)

        # Escalated stuck PRs do not invoke the Builder callback.
        fp = hashlib.sha256(b"check test: failed").hexdigest()[:16]
        st_stuck = {
            "last_head": "c" * 40,
            "first_fix": al.iso(al.now()),
            "history": [{"head": "1" * 12, "fp": fp, "count": 1}, {"head": "2" * 12, "fp": fp, "count": 1}],
        }
        c_esc = al.Coordinator(
            {**cfg, "AGENTOPS_OWNER_LOGIN": "owner"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: Fake({}),
            out=lambda *_: None,
            callback_fn=failing_cb,
        )
        res_esc = c_esc.needs_fix(Fake({}), REPO, 1, pr(), set(), None, st_stuck, al.DEFAULTS, ["check test: failed"])
        self.assertIn("needs human", res_esc)
        self.assertEqual(len(calls), 1)

    def test_needs_fix_callback_edge_cases_and_state_roundtrip(self):
        import http.client
        import urllib.error

        # Malformed URL and unsupported scheme both fail open without aborting needs_fix.
        for bad_url in ("https://[::1", "ftp://callback.example/hook"):
            logs = []
            c_bad = al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_CALLBACK_URL": bad_url, "AGENTOPS_FIX_CALLBACK_TIMEOUT": "bad"},
                token_fn=lambda r, o: "tok",
                client=lambda tok: Fake({}),
                out=logs.append,
                callback_fn=lambda *_: 200,
            )
            self.assertEqual(c_bad.fix_callback_timeout, 5.0)
            gh = Fake({})
            res = c_bad.needs_fix(gh, REPO, 1, pr(), set(), None, {}, al.DEFAULTS, ["check test: failed"])
            self.assertIn("needs fix", res)
            self.assertTrue(any("warning:" in line for line in logs))
            self.assertTrue(any(m == "POST" and p.endswith("/comments") for m, p, _ in gh.writes))

        # HTTPException and HTTPError and non-2xx all fail open and leave notified_fix unset.
        def raise_http_exc(*_):
            raise http.client.BadStatusLine("truncated")

        def raise_http_err(*_):
            raise urllib.error.HTTPError("https://callback.example/hook", 503, "unavailable", {}, None)

        for cb_fn, expected_msg in (
            (raise_http_exc, "BadStatusLine"),
            (raise_http_err, "HTTP 503"),
            (lambda *_: 502, "HTTP 502"),
        ):
            logs = []
            c_err = al.Coordinator(
                {"AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_CALLBACK_URL": "https://callback.example/hook"},
                token_fn=lambda r, o: "tok",
                client=lambda tok: Fake({}),
                out=logs.append,
                callback_fn=cb_fn,
            )
            st = {}
            c_err.needs_fix(Fake({}), REPO, 1, pr(), set(), None, st, al.DEFAULTS, ["check test: failed"])
            self.assertNotIn("notified_fix", st)
            self.assertTrue(any(expected_msg in line for line in logs))

        # Unsigned mode omits signature header and notified_fix survives save_state -> state round-trip.
        sent = []
        c_unsigned = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_FIX_CALLBACK_URL": "https://callback.example/hook"},
            token_fn=lambda r, o: "tok",
            client=lambda tok: Fake({}),
            out=lambda *_: None,
            callback_fn=lambda url, raw, headers, timeout: (sent.append(headers), 200)[1],
        )
        gh = Fake({})
        c_unsigned.needs_fix(gh, REPO, 1, pr(), set(), None, {}, al.DEFAULTS, ["check test: failed"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("X-AgentOps-Signature-256", sent[0])
        saved_body = next(b["body"] for m, p, b in gh.writes if m == "POST" and p.endswith("/comments"))
        comment = {"id": 99, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": saved_body}
        cid, loaded_st = c_unsigned.state(gh, REPO, 1, comments=[comment])
        self.assertEqual(cid, 99)
        self.assertEqual(loaded_st["notified_fix"]["head"], SHA[:12])
        # Second pass using loaded state suppresses duplicate callback.
        c_unsigned.needs_fix(gh, REPO, 1, pr(), {"agent:needs-fix"}, cid, loaded_st, al.DEFAULTS, ["check test: failed"])
        self.assertEqual(len(sent), 1)

    def test_red_card_waits_for_required_checks_and_excludes_approval_gate(self):
        rules = [{
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": "unit"},
                    {"context": "lint"},
                    {"context": "risk-gate"},
                    {"context": "owner-approval-gate"},
                ],
            },
        }]
        risk_need_owner = {"context": "risk-gate", "state": "failure", "description": "R2: needs owner-approved", "creator": GHA}
        custom_owner_wait = {"context": "owner-approval-gate", "state": "pending", "description": "waiting for owner-approved", "creator": GHA}
        gov_run_fail = {"id": 90, "name": "Evaluate PR governance", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}
        unit_ok = {"id": 10, "name": "unit", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}
        lint_ok = {"id": 11, "name": "lint", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}
        lint_pending = dict(lint_ok, status="in_progress", conclusion=None)
        red_policy = {"autoland": {"merge_deploys": True}}
        extra = {f"/repos/{REPO}/rules/branches/main": rules}

        # 1) Just opened: zero runs, only risk-gate waiting for owner -> MUST wait, NO card.
        _, fake0, res0 = run(routes(pr(), [], [risk_need_owner], policy=red_policy, extra=extra))
        self.assertEqual(res0, "wait")
        self.assertFalse(any("Owner Decision Card" in (w[2] or {}).get("body", "") for w in fake0.writes if w[0] == "POST"))

        # 2) Missing required check `lint` -> MUST wait, NO card.
        _, fake1, res1 = run(routes(pr(), [unit_ok, gov_run_fail], [risk_need_owner, custom_owner_wait], policy=red_policy, extra=extra))
        self.assertEqual(res1, "wait")
        self.assertFalse(any("Owner Decision Card" in (w[2] or {}).get("body", "") for w in fake1.writes if w[0] == "POST"))

        # 3) `lint` still in_progress -> MUST wait, NO card.
        _, fake2, res2 = run(routes(pr(), [unit_ok, lint_pending, gov_run_fail], [risk_need_owner, custom_owner_wait], policy=red_policy, extra=extra))
        self.assertEqual(res2, "wait")
        self.assertFalse(any("Owner Decision Card" in (w[2] or {}).get("body", "") for w in fake2.writes if w[0] == "POST"))

        # 4) Both required checks pass; approval gates still failing/pending -> RED card sent with 2 passed, 0 failed!
        brief_prompts = []
        r_green = routes(pr(), [unit_ok, lint_ok, gov_run_fail], [risk_need_owner, custom_owner_wait], policy=red_policy, extra=extra)
        fake3 = Fake(r_green)
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss", "AGENTOPS_REVIEWER_LOGINS": ""},
            token_fn=lambda role, owner: "tok",
            client=lambda tok: fake3,
            out=lambda *_: None,
            brief_fn=lambda sys_p, user_p: (brief_prompts.append(user_p), "更新生产配置；可控；建议批准")[1],
        )
        res3 = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res3)
        cards = [w[2]["body"] for w in fake3.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"]]
        self.assertEqual(len(cards), 1)
        self.assertIn("- **CI checks**: 2 passed, 0 failed", cards[0])
        self.assertIn('"ci_passed": true', cards[0])
        self.assertEqual(len(brief_prompts), 1)
        self.assertIn("CI status: 2 passed, 0 failed", brief_prompts[0])
        self.assertNotIn("1 failed", brief_prompts[0])

    def test_red_pr_real_ci_failure_routes_to_fix_then_cards_on_green_new_head(self):
        red_policy = {"autoland": {"merge_deploys": True}}
        risk_need_owner = {"context": "risk-gate", "state": "failure", "description": "R2: needs owner-approved", "creator": GHA}
        # Head 1: real CI fails -> goes to agent:needs-fix, NO Owner Decision Card.
        _, fake_fail, res_fail = run(routes(pr(), [bad_run], [risk_need_owner], policy=red_policy))
        self.assertIn("needs fix", res_fail)
        self.assertIn(("POST", f"/repos/{REPO}/issues/1/labels", {"labels": ["agent:needs-fix"]}), fake_fail.writes)
        self.assertFalse(any("Owner Decision Card" in (w[2] or {}).get("body", "") for w in fake_fail.writes if w[0] == "POST"))

        # Head 2: author/autofix pushes fix, CI passes -> RED Owner Decision Card is sent cleanly.
        sha2 = "b" * 40
        pr2 = pr(head={"sha": sha2, "ref": "feat", "repo": {"full_name": REPO}}, labels=[{"name": "agent:needs-fix"}])
        receipt_sha2 = {
            "id": 78,
            "user": {"login": "acme-opencode-reviewer[bot]", "type": "Bot"},
            "body": f'<!-- ai-review-receipt:v1 {{"review":{{"commit_sha":"{sha2}","status":"completed","unresolved_findings":false}}}} -->',
        }
        r2 = routes(pr2, [ok_run], [risk_need_owner], comments=[receipt_sha2], policy=red_policy)
        r2[f"/repos/{REPO}/commits/{sha2}/check-runs"] = {"check_runs": [ok_run]}
        r2[f"/repos/{REPO}/commits/{sha2}/statuses"] = [risk_need_owner]
        _, fake_ok, res_ok = run(r2)
        self.assertIn("needs human (RED)", res_ok)
        cards = [w[2]["body"] for w in fake_ok.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"]]
        self.assertEqual(len(cards), 1)
        self.assertIn("- **CI checks**: 1 passed, 0 failed", cards[0])
        self.assertIn(f'"head_sha": "{sha2}"', cards[0])

    def test_ci_pending_timeout_sends_no_card_and_marks_state_for_daily_digest(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "unit"}]}}]
        old_st = {"ci_waiting_head": SHA, "ci_waiting_since": "2020-01-01T00:00:00Z"}
        state_comment = {
            "id": 42,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(old_st)} -->\n**Autoland:** waiting for checks",
        }
        r = routes(
            pr(),
            [{"id": 1, "name": "unit", "status": "in_progress", "conclusion": None}],
            [],
            comments=[state_comment],
            policy={"autoland": {"merge_deploys": True, "ci_wait_timeout_hours": 2}},
            extra={f"/repos/{REPO}/rules/branches/main": rules},
        )
        _, fake, res = run(r)
        self.assertEqual(res, "wait")
        # Must NOT send any Owner Decision Card or apply needs-human label.
        self.assertFalse(any("Owner Decision Card" in (w[2] or {}).get("body", "") for w in fake.writes if w[0] == "POST"))
        self.assertFalse(any(w[1].endswith("/labels") and "needs-human" in (w[2] or {}).get("labels", []) for w in fake.writes))
        # State comment must be updated with ci_waiting_timed_out=True for daily digest.
        patches = [w[2]["body"] for w in fake.writes if w[0] == "PATCH" and w[1].endswith("/comments/42")]
        self.assertEqual(len(patches), 1)
        self.assertIn('"ci_waiting_timed_out": true', patches[0])

    def test_stuck_real_ci_failure_forces_daily_digest_and_ci_passed_false(self):
        hist = [{"head": h * 12, "fp": "", "count": 1} for h in "bc"]
        probe = {}
        c_probe, _, _ = run(routes(pr(), [bad_run], [ai_ok]))
        c_probe.needs_fix(Fake({}), REPO, 1, pr(), set(), None, probe, al.DEFAULTS, ["check test: assert 1 == 2"])
        fp = probe["history"][-1]["fp"]
        for h in hist:
            h["fp"] = fp
        st = {"history": hist, "last_head": "c" * 40, "first_fix": "2099-01-01T00:00:00Z"}
        state_comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx"}
        _, fake, res = run(routes(pr(), [bad_run], [ai_ok], comments=[state_comment]))
        self.assertIn("needs human", res)
        self.assertFalse(any(w[1].endswith("/assignees") for w in fake.writes))
        saved = next(w[2]["body"] for w in fake.writes if w[1].endswith("/issues/comments/9"))
        self.assertIn('"card_urgency": "daily_digest"', saved)
        self.assertIn('"escalated_can_approve": false', saved)
        self.assertIn("no progress", saved)

    def test_workflow_403_new_head_posts_fresh_decision_card(self):
        reason = "modifies .github/workflows (GitHub refused the merge with 403; owner must merge manually)"
        st = {
            "escalated": reason,
            "escalated_head": "c" * 40,
            "card_urgency": "daily_digest",
            "escalated_can_approve": False,
        }
        state_comment = {
            "id": 9,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx",
        }
        extra = {f"/repos/{REPO}/pulls/1/files": [{"filename": ".github/workflows/ci.yml"}]}
        r = routes(
            pr(labels=[{"name": "owner-approved"}, {"name": "needs-human"}]),
            [ok_run],
            [ai_ok, risk_ok,
             {"context": "clearing-label", "state": "success",
              "description": "owner-approved for PR 1 at event 10 on this head", "creator": GHA}],
            comments=[receipt(), state_comment],
            extra=extra,
        )
        r["merge_status"] = 403
        _, fake, res = run(r)
        self.assertIn("owner must merge manually", res)
        cards = [
            w[2]["body"] for w in fake.writes
            if w[0] == "POST" and w[1].endswith("/issues/1/comments") and "@boss needs a human:" in (w[2] or {}).get("body", "")
        ]
        self.assertEqual(len(cards), 1)
        self.assertIn(SHA, cards[0])
        saved = next(w[2]["body"] for w in fake.writes if w[1].endswith("/issues/comments/9"))
        self.assertIn(f'"escalated_head": "{SHA}"', saved)

    def test_advisory_review_carries_across_clean_base_merge_without_waiting(self):
        base_sha = "d" * 40
        merge_sha = "e" * 40
        approved_diff = carry_diff()
        merged_diff = carry_diff(index="3333333..4444444", start=42, context="def other():")
        st = {
            "_head": SHA,
            "ai_head": SHA,
            "ai_since": al.iso(al.now() - al.timedelta(minutes=5)),
            "ai_reviewed_head": SHA,
            "ai_reviewed_summary": "0 条意见（建议性）",
        }
        state_comment = {
            "id": 9,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx",
        }
        merged_pr = pr(
            head={"sha": merge_sha, "ref": "feat/x", "repo": {"full_name": REPO}},
            base={"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}},
        )
        extra = {
            f"/repos/{REPO}/commits/{merge_sha}/check-runs": {"check_runs": [ok_run]},
            f"/repos/{REPO}/commits/{merge_sha}/statuses": [risk_ok],
            f"/repos/{REPO}/commits/{merge_sha}": {
                "sha": merge_sha,
                "parents": [{"sha": SHA}, {"sha": base_sha}],
                "committer": {"login": "web-flow"},
                "commit": {"verification": {"verified": True}},
            },
            f"/repos/{REPO}/compare/{base_sha}...{SHA}": approved_diff,
            f"/repos/{REPO}/compare/{base_sha}...{merge_sha}": merged_diff,
        }
        r = routes(merged_pr, [ok_run], [risk_ok], comments=[state_comment], extra=extra)
        _, _, res = run(r)
        self.assertTrue(res.startswith("merged"), res)

        # Carry-forward must survive a first evaluation with pending CI followed by a second with passing CI.
        pending_extra = dict(extra)
        pending_extra[f"/repos/{REPO}/commits/{merge_sha}/check-runs"] = {"check_runs": [dict(ok_run, status="in_progress")]}
        _, fake_pending, res_pending = run(routes(merged_pr, [ok_run], [risk_ok], comments=[state_comment], extra=pending_extra))
        self.assertEqual(res_pending, "wait")
        persisted_body = next(w[2]["body"] for w in fake_pending.writes if w[0] == "PATCH" and w[1].endswith("/comments/9"))
        persisted_comment = {"id": 9, "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}, "body": persisted_body}
        _, _, res_after_ci = run(routes(merged_pr, [ok_run], [risk_ok], comments=[persisted_comment], extra=extra))
        self.assertTrue(res_after_ci.startswith("merged"), res_after_ci)

        # If a newer review is actively running on this head, do not bypass wait with a cached summary.
        restarted_receipt = {
            "id": 79,
            "user": REVIEWER,
            "body": f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{merge_sha}","status":"running"}}}} -->',
        }
        _, _, res_restarted = run(routes(merged_pr, [ok_run], [risk_ok], comments=[persisted_comment, restarted_receipt], extra=extra))
        self.assertEqual(res_restarted, "wait")

        # If the PR diff changed during the merge, advisory review must NOT carry and must wait.
        changed_extra = dict(extra)
        changed_extra[f"/repos/{REPO}/compare/{base_sha}...{merge_sha}"] = carry_diff().replace("+new\n", "+changed\n")
        _, _, res_changed = run(routes(merged_pr, [ok_run], [risk_ok], comments=[state_comment], extra=changed_extra))
        self.assertEqual(res_changed, "wait")

        # Unverified merge commits must NOT carry advisory review either.
        unverified_extra = dict(extra)
        unverified_extra[f"/repos/{REPO}/commits/{merge_sha}"] = {
            "sha": merge_sha,
            "parents": [{"sha": SHA}, {"sha": base_sha}],
            "committer": {"login": "web-flow"},
            "commit": {"verification": {"verified": False}},
        }
        _, _, res_unverified = run(routes(merged_pr, [ok_run], [risk_ok], comments=[state_comment], extra=unverified_extra))
        self.assertEqual(res_unverified, "wait")

    def test_owner_approval_does_not_shorten_the_advisory_review_window(self):
        def timeline(labeled_at):
            return {f"/repos/{REPO}/issues/1/timeline": [
                {"event": "committed", "sha": SHA},
                {"id": 99, "event": "labeled", "label": {"name": "owner-approved"}, "created_at": labeled_at,
                 "actor": {"login": "boss", "type": "User"}},
            ]}

        approved = pr(labels=[{"name": "owner-approved"}])
        early = timeline("2026-12-01T00:00:00Z")
        # No receipt yet: an approval seconds after opening still waits for the review.
        self.assertEqual(run(routes(approved, [ok_run], [risk_ok], comments=[], extra=early))[2], "wait")
        # The window stays bounded, so a missing reviewer cannot hold an approved PR.
        no_wait = {"autoland": {"ai_review_wait_minutes": 0}}
        res = run(routes(approved, [ok_run], [risk_ok], comments=[], extra=early, policy=no_wait))[2]
        self.assertTrue(res.startswith("merged"), res)
        # A clean receipt ends the wait at once.
        res = run(routes(approved, [ok_run], [risk_ok], comments=[receipt()], extra=early))[2]
        self.assertTrue(res.startswith("merged"), res)

        # block-severe: a P1 posted after the approval was never seen by the Owner, so it blocks.
        p1 = dict(receipt(True, "- **[P1]** wrong environment check"), updated_at=al.iso(al.now()))
        severe = {"ai_review": "block-severe"}
        res = run(routes(approved, [ok_run], [risk_ok], comments=[p1], extra=early, policy=severe))[2]
        self.assertIn("needs fix", res)

    def test_advisory_followup_commit_caps_idle_wait_but_keeps_full_wait_when_running(self):
        old_sha = "b" * 40
        st = {
            "_head": old_sha,
            "ai_head": old_sha,
            "ai_since": al.iso(al.now() - al.timedelta(minutes=20)),
        }
        prev_comment = {
            "id": 9,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(st)} -->\nx",
        }
        # First sight of a follow-up commit writes a 5m deadline (ai_review_followup_wait_minutes).
        _, fake1, res1 = run(routes(pr(), [ok_run], [risk_ok], comments=[prev_comment]))
        self.assertEqual(res1, "wait")
        patch1 = next(w[2]["body"] for w in fake1.writes if w[0] == "PATCH" and w[1].endswith("/comments/9"))
        self.assertIn("(5m max; until ", patch1)
        self.assertIn(f'"ai_followup_head": "{SHA}"', patch1)

        # After 5 minutes with no reviewer activity, follow-up commit merges without waiting 30m.
        st_5m = {
            "_head": SHA,
            "ai_head": SHA,
            "ai_followup_head": SHA,
            "ai_since": al.iso(al.now() - al.timedelta(minutes=5)),
        }
        c_5m = {
            "id": 9,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": f"{al.STATE_MARK}{json.dumps(st_5m)} -->\nx",
        }
        _, _, res_5m = run(routes(pr(), [ok_run], [risk_ok], comments=[c_5m]))
        self.assertTrue(res_5m.startswith("merged"), res_5m)

        # If a reviewer actually started (running receipt on this head), keep waiting up to full 30m.
        running_receipt = {
            "id": 78,
            "user": REVIEWER,
            "body": f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{SHA}","status":"running"}}}} -->',
        }
        _, _, res_running = run(routes(pr(), [ok_run], [risk_ok], comments=[c_5m, running_receipt]))
        self.assertEqual(res_running, "wait")

    def test_escalate_skips_duplicate_decision_card_posted_concurrently_for_same_head(self):
        existing_meta = {
            "repo": REPO,
            "pr": 1,
            "head_sha": SHA,
            "deploy": True,
            "tier": "RED",
            "urgency": "immediate",
            "ci_passed": True,
            "categories": ["production_deploy"],
        }
        existing_card = {
            "id": 88,
            "user": {"login": "cgl-agent-coordinator[bot]", "type": "Bot"},
            "body": (
                "@boss needs a human: merge triggers a deploy\n\n"
                "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.\n\n"
                f"<!-- agentops-decision {json.dumps(existing_meta, sort_keys=True)} -->"
            ),
        }
        r = routes(
            pr(),
            [ok_run],
            [risk_ok],
            comments=[receipt(), existing_card],
            policy={"autoland": {"merge_deploys": True}},
        )
        _, fake, res = run(r)
        self.assertIn("needs human", res)
        posted_cards = [
            w[2]["body"] for w in fake.writes
            if w[0] == "POST" and w[1].endswith("/issues/1/comments") and "agentops-decision" in (w[2] or {}).get("body", "")
        ]
        self.assertEqual(len(posted_cards), 0)


if __name__ == "__main__":
    unittest.main()
