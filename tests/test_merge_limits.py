"""The limits that hold back unattended merging (gates/merge_limits.py)."""
import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from gates import merge_limits as ml
from tests.test_autoland import REPO, SHA, Fake, ai_ok, al, bad_run, ok_run, pr, risk_ok, routes, run

ACT = {"slug": "github-actions"}
COORD = {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}
TIP, CULPRIT, GOOD = "1" * 40, "2" * 40, "3" * 40
RULES = {f"/repos/{REPO}/rules/branches/main": [{"type": "required_status_checks", "parameters": {
    "required_status_checks": [{"context": c} for c in ("test", "pr-template", "risk-gate")]}}]}
TPL_OK = {**ai_ok, "context": "pr-template"}
NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


def job(conclusion, ident=5, name="test"):
    return {"id": ident, "name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion, "app": ACT}


def main_history(*results):
    """Newest first: (sha, conclusion of the required check `test`, or None while it runs)."""
    out = {f"/repos/{REPO}/commits": [{"sha": sha} for sha, _ in results], **RULES}
    for sha, conclusion in results:
        out[f"/repos/{REPO}/commits/{sha}/check-runs"] = {"check_runs": [job(conclusion), job("failure", 6, "nightly scan")]}
    return out


def merges(fake):
    return [w for w in fake.writes if w[1].endswith("/merge")]


def state_of(fake):
    bodies = [w[2]["body"] for w in fake.writes if w[2] and str(w[2].get("body", "")).startswith(al.STATE_MARK)]
    return json.loads(bodies[-1][len(al.STATE_MARK):bodies[-1].index(" -->")])


def with_state(state):
    return {"id": 42, "user": COORD, "body": f"{al.STATE_MARK}{json.dumps(state)} -->\nx"}


class RedDefaultBranchTests(unittest.TestCase):
    def evaluate(self, history, behind=1, **kw):
        extra = {**history, f"/repos/{REPO}/compare/{TIP}...{SHA}": {"behind_by": behind}}
        return run(routes(pr(**kw), [ok_run], [ai_ok, risk_ok, TPL_OK], extra=extra))

    def test_a_failing_required_check_holds_every_change_without_the_newest_commit(self):
        for history in (main_history((TIP, "failure"), (GOOD, "success")),
                        main_history((TIP, None), (CULPRIT, "failure"), (GOOD, "success")),
                        main_history((TIP, "cancelled"), (CULPRIT, "timed_out"))):
            _, fake, res = self.evaluate(history)
            self.assertEqual((res, merges(fake)), ("wait", []))
            self.assertIn("the default branch fails test;", state_of(fake)["held"][1])
            self.assertNotIn("needs-human", json.dumps(fake.writes))

    def test_a_repair_based_on_the_newest_commit_still_merges(self):
        _, fake, _ = self.evaluate(main_history((TIP, "failure"), (GOOD, "success")), behind=0)
        self.assertTrue(merges(fake))

    def test_other_checks_and_repaired_branches_do_not_hold(self):
        for history in (main_history((TIP, "success"), (CULPRIT, "failure")), main_history((TIP, None), (GOOD, "success")),
                        main_history()):
            self.assertTrue(merges(self.evaluate(history)[1]))

    def test_the_hold_is_noted_once_and_never_escalates(self):
        _, fake, _ = self.evaluate(main_history((TIP, "failure")))
        state = {**state_of(fake), "waiting_head": SHA, "waiting_since": "2026-01-01T00:00:00Z"}
        extra = main_history((TIP, "failure"))
        _, fake, res = run(routes(pr(), [ok_run], [ai_ok, risk_ok, TPL_OK], comments=[with_state(state)], extra=extra),
                           {"AGENTOPS_REVIEWER_LOGINS": ""})
        self.assertEqual((res, merges(fake)), ("wait", []))
        self.assertNotIn("escalated", json.dumps(fake.writes))
        self.assertFalse([w for w in fake.writes if w[1].endswith("/comments")])


class RevertTests(unittest.TestCase):
    def repair(self, history, *, attempt=2, merged_by=COORD, ref="feat/x", reverted=False, answer=True, ci=True):
        pull = {"number": 7, "node_id": "PR_7", "merged_by": merged_by, "merge_commit_sha": CULPRIT, "head": {"ref": ref}}
        r = {**history, f"/repos/{REPO}": {"default_branch": "main"},
             "/search/issues": {"items": [{"repository_url": f"https://api.github.com/repos/{REPO}"}] * 2},
             f"/repos/{REPO}/commits/{CULPRIT}/pulls": [{"number": 7, "merged_at": "x", "merge_commit_sha": CULPRIT}],
             f"/repos/{REPO}/pulls/7": pull,
             f"/repos/{REPO}/issues/7/comments": [with_state({"reverted": CULPRIT})] if reverted else []}
        fake, ci_fake = Fake(r), Fake({f"/repos/{REPO}/actions/jobs/5": {"run_attempt": attempt}})
        call = fake.call

        def with_graphql(method, path, body=None, accept=None):
            status, data = call(method, path, body)
            if path == "/graphql" and answer:
                data = {"data": {"revertPullRequest": {"revertPullRequest": {"number": 8}}}}
            return status, data

        fake.call, told = with_graphql, []
        clients = {"coordinator": fake, "ci": ci_fake}
        coord = al.Coordinator({"AGENTOPS_OWNERS": "acme"}, token_fn=lambda role, _: role if role != "ci" or ci else None,
                               client=clients.get, out=lambda *_: None, notify_fn=told.append)
        ml.repair_branches(coord, fake, "acme", NOW)
        return [w for w in fake.writes if w[1] == "/graphql"], ci_fake.writes, told

    BROKEN = main_history((TIP, "failure"), (CULPRIT, "failure"), (GOOD, "success"))

    def test_the_merge_that_broke_the_branch_is_reverted_by_a_pull_request(self):
        reverts, reruns, told = self.repair(self.BROKEN)
        self.assertEqual(len(reverts), 1)
        sent = reverts[0][2]["variables"]
        self.assertEqual(sent["id"], "PR_7")
        for part in ("## AI assistance", "## What changed\n- Reverts #7.", "## How verified\n- `test` passed"):
            self.assertIn(part, sent["body"])
        self.assertEqual((reruns, told), ([], []))

    def test_a_failure_is_run_again_before_anything_is_reverted(self):
        reverts, reruns, _ = self.repair(self.BROKEN, attempt=1)
        self.assertEqual(reverts, [])
        self.assertEqual(reruns, [("POST", f"/repos/{REPO}/actions/jobs/5/rerun", None)])
        self.assertTrue(self.repair(self.BROKEN, attempt=1, ci=False)[0])

    def test_only_a_known_unattended_merge_is_reverted_once(self):
        cases = [dict(merged_by={"login": "boss", "type": "User"}), dict(ref="revert-6-feat/x"), dict(reverted=True)]
        for case in cases:
            self.assertEqual(self.repair(self.BROKEN, **case)[0], [], case)
        for history in (main_history((TIP, "failure"), (CULPRIT, "failure")),  # no earlier success: cause unclear
                        main_history((TIP, "success"), (CULPRIT, "failure"), (GOOD, "success"))):
            self.assertEqual(self.repair(history)[0], [])

    def test_the_owner_is_told_when_github_refuses_the_revert(self):
        reverts, _, told = self.repair(self.BROKEN, answer=False)
        self.assertEqual((len(reverts), len(told)), (1, 1))
        self.assertIn("could not be reverted", told[0])


class StopSwitchTests(unittest.TestCase):
    CFG = {"AGENTOPS_TELEGRAM_BOT_TOKEN": "example", "AGENTOPS_TELEGRAM_CHAT_ID": "chat"}

    def merge(self, answer, webhook="https://router.example/telegram"):
        with patch("urllib.request.urlopen", side_effect=lambda *_, **__: io.BytesIO(json.dumps({"result": {"url": webhook}}).encode())), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = [answer]
            coord, fake, res = run(routes(pr(), [ok_run], [ai_ok, risk_ok]), self.CFG)
            asked = opener.return_value.open.call_args
        return coord, bool(merges(fake)), res, asked and asked.args[0]

    def test_merges_only_while_the_switch_is_on(self):
        coord, done, _, req = self.merge(io.BytesIO(b'{"paused":false}'))
        self.assertEqual((done, coord.switch_unread, req.full_url), (True, False, "https://router.example/merge-switch"))
        coord, done, res, _ = self.merge(io.BytesIO(b'{"paused":true}'))
        self.assertEqual((done, coord.switch_unread, res), (False, False, "wait"))

    def test_an_unreadable_switch_stops_merging_and_is_reported(self):
        for answer in (io.BytesIO(b"{}"), io.BytesIO(b"[]"), io.BytesIO(b"no json"), urllib.error.URLError("down"),
                       urllib.error.HTTPError("https://router.example", 401, "x", {}, io.BytesIO(b""))):
            coord, done, _, _ = self.merge(answer)
            self.assertEqual((done, coord.switch_unread), (False, True), answer)
        self.assertFalse(self.merge(None, webhook="https://other.example/hook")[1])

    def test_a_bot_without_buttons_has_no_switch(self):
        _, done, _, req = self.merge(None, webhook="")
        self.assertEqual((done, req), (True, None))


class NewVersionTests(unittest.TestCase):
    CFG = {"AGENTOPS_AUTHORS": "cgl-agent-builder[bot] dependabot[bot]"}

    def update(self, days, *, state=None, version="1.0.1", name="x", policy=None, labels=(), runs=(ok_run,), extra=None):
        date = al.iso(al.now() - timedelta(days=days))
        message = (f"Bump x from 1.0.0 to {version}\n\n---\nupdated-dependencies:\n- dependency-name: {name}\n"
                   f"  dependency-version: {version}\n  update-type: version-update:semver-patch\n...\n")
        commit = {"author": {"login": al.DEPENDABOT}, "commit": {
            "message": message, "verification": {"verified": True}, "committer": {"date": date}}}
        pull = pr(user={"login": al.DEPENDABOT, "type": "Bot"}, created_at=date, labels=[{"name": x} for x in labels],
                  head={"sha": SHA, "ref": "dependabot/pip/x", "repo": {"full_name": REPO}})
        _, fake, res = run(routes(pull, list(runs), [risk_ok], comments=[with_state(state)] if state else [], policy=policy,
                                  extra={f"/repos/{REPO}/pulls/1/commits": [commit], **(extra or {})}), self.CFG)
        return fake, res

    def test_a_new_version_waits_three_days_without_asking_anyone(self):
        fake, res = self.update(2)
        self.assertEqual((res, merges(fake)), ("wait", []))
        self.assertIn("new version, merges from", state_of(fake)["held"][1])
        self.assertTrue(merges(self.update(3.1)[0]))

    def test_a_rebase_does_not_restart_the_wait_but_another_version_does(self):
        state = {**state_of(self.update(2)[0])}
        state["versions_seen"]["x@1.0.1"] = al.iso(al.now() - timedelta(days=4))
        self.assertTrue(merges(self.update(0, state=state)[0]))
        self.assertFalse(merges(self.update(0, state=state, version="1.0.2")[0]))

    def test_versions_of_the_own_organizations_do_not_wait(self):
        name = "acme/tools/.github/workflows/check.yml"
        self.assertNotIn("held", state_of(self.update(0, name=name)[0]))
        self.assertIn("held", state_of(self.update(0, name="acme-evil/tools")[0]))

    def test_setting_and_owner_approval(self):
        self.assertTrue(merges(self.update(0, policy={"autoland": {"dependabot_min_age_days": 0}})[0]))
        for wrong in (-1, True, "0"):
            self.assertFalse(merges(self.update(0, policy={"autoland": {"dependabot_min_age_days": wrong}})[0]))
        timeline = {f"/repos/{REPO}/issues/1/timeline": [
            {"event": "committed", "sha": SHA},
            {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}}]}
        self.assertTrue(merges(self.update(0, labels=["owner-approved"], extra=timeline)[0]))

    def test_a_failing_update_is_repaired_at_once(self):
        self.assertIn("needs fix", self.update(0, runs=(bad_run,))[1])


if __name__ == "__main__":
    unittest.main()
