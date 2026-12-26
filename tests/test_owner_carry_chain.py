"""An approval survives repeated base updates of an unchanged diff, and a stale merge preview."""

import json
import unittest

from test_autoland import REPO, SHA, ai_ok, al, carry_diff, ok_run, pr, risk_ok, routes, run

BOT = {"login": "cgl-agent-coordinator[bot]", "type": "Bot"}
H1, H2, B1, B2, ROGUE = "1" * 40, "2" * 40, "b" * 40, "c" * 40, "9" * 40
UPDATE = ("PUT", f"/repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": SHA})


def merge(first, second, **over):
    return {"parents": [{"sha": first}, {"sha": second}], "committer": {"login": "web-flow"},
            "commit": {"verification": {"verified": True}}, **over}


def label(login="boss"):
    return {"id": 99, "event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": login, "type": "User"}}


def commits(*shas):
    return [{"event": "committed", "sha": sha} for sha in shas]


def state_comment(state):
    return {"id": 42, "user": BOT, "body": f"{al.STATE_MARK}{al.dump_state(state)} -->"}


class ChainTests(unittest.TestCase):
    """O was approved, H1 = merge(O, B1) carried it, and H2 = merge(H1, B2) is the head."""

    def setUp(self):
        self.patch_id = al.normalized_patch_id(carry_diff())
        self.routes = {
            f"/repos/{REPO}/issues/1/timeline": [*commits(SHA), label(), *commits(B1, H1, H2)],
            f"/repos/{REPO}/commits/{H1}": merge(SHA, B1),
            f"/repos/{REPO}/commits/{H2}": merge(H1, B2),
            f"/repos/{REPO}/compare/{B1}...{B2}": {"status": "ahead"},
            f"/repos/{REPO}/compare/{B2}...{SHA}": carry_diff(),
            f"/repos/{REPO}/compare/{B2}...{H2}": carry_diff(start=77, index="3333333..4444444"),
        }
        self.state = {"owner_approved_carry": {"approved_sha": H1, "base_ref": "main", "base_sha": B2, "patch_id": self.patch_id}}

    def approved(self, head=H2):
        coord = al.Coordinator({"AGENTOPS_OWNER_LOGIN": "boss"})
        pull = pr(head={"sha": head}, base={"ref": "main", "sha": B2})
        return coord.is_owner_approved(al_fake(self.routes), REPO, 1, head, {"owner-approved"}, {}, st=self.state, pr=pull)

    def test_second_update_keeps_the_approval_and_names_the_approved_head(self):
        self.assertTrue(self.approved())
        record = {"old_head": SHA, "new_head": H2, "patch_id": self.patch_id, "result": "carried"}
        self.assertEqual(self.state["owner_approval_carried"], record)
        self.assertTrue(self.approved(), "the next evaluation of the same head agrees")

    def test_an_update_from_outside_after_a_recorded_one_also_carries(self):
        self.state["owner_approved_carry"]["approved_sha"] = SHA
        self.assertTrue(self.approved())
        del self.state["owner_approved_carry"]
        self.assertTrue(self.approved())

    def test_anything_but_verified_base_merges_of_the_same_diff_voids_it(self):
        changes = {
            "unsigned merge": {f"/repos/{REPO}/commits/{H1}": merge(SHA, B1, commit={"verification": {"verified": False}})},
            "merge by someone else": {f"/repos/{REPO}/commits/{H1}": merge(SHA, B1, committer={"login": "cgl-agent-builder[bot]"})},
            "ordinary commit in between": {f"/repos/{REPO}/commits/{H1}": {**merge(SHA, B1), "parents": [{"sha": SHA}]}},
            "merge of something that is not the base": {f"/repos/{REPO}/compare/{B1}...{B2}": {"status": "diverged"}},
            "chain does not reach the approved head": {f"/repos/{REPO}/commits/{H1}": merge(ROGUE, B1)},
            "changed diff": {f"/repos/{REPO}/compare/{B2}...{H2}": carry_diff(body=("-old", "+new", "+more"))},
            "approved head gone": {f"/repos/{REPO}/compare/{B2}...{SHA}": None},
            "extra commit": {f"/repos/{REPO}/issues/1/timeline": [*commits(SHA), label(), *commits(H1, ROGUE, H2)]},
            "label by someone else": {f"/repos/{REPO}/issues/1/timeline": [*commits(SHA), label("intruder"), *commits(H1, H2)]},
            "force push": {f"/repos/{REPO}/issues/1/timeline": [*commits(SHA), label(), *commits(H1, H2), {"event": "head_ref_force_pushed"}]},
        }
        for name, change in changes.items():
            with self.subTest(name):
                saved = dict(self.routes)
                self.routes.update(change)
                self.assertFalse(self.approved())
                self.assertNotIn("owner_approval_carried", self.state)
                self.routes = saved

    def test_the_coordinator_record_must_fit_the_chain(self):
        for name, value in (("approved_sha", ROGUE), ("patch_id", "0" * 64), ("patch_id", ""), ("base_ref", "other")):
            with self.subTest(name=name, value=value):
                self.state = {"owner_approved_carry": {**self.state["owner_approved_carry"], name: value}}
                self.assertFalse(self.approved())

    def test_chain_length_is_limited(self):
        heads = [format(i, "x") * 40 for i in range(1, al_carry().MAX_CHAIN + 2)]
        previous = SHA
        for head in heads:
            self.routes[f"/repos/{REPO}/commits/{head}"] = merge(previous, B2)
            self.routes[f"/repos/{REPO}/compare/{B2}...{head}"] = carry_diff()
            previous = head
        del self.state["owner_approved_carry"]
        for count, expected in ((al_carry().MAX_CHAIN, True), (al_carry().MAX_CHAIN + 1, False)):
            self.routes[f"/repos/{REPO}/issues/1/timeline"] = [*commits(SHA), label(), *commits(*heads[:count])]
            self.assertEqual(self.approved(heads[count - 1]), expected)


class StalePreviewTests(unittest.TestCase):
    """GitHub kept the test merge of an older base; `main` is at LIVE now."""

    LIVE, OLD, PREVIEW = "7" * 40, "d" * 40, "f" * 40

    def evaluate(self, theirs, **pull):
        behind = pr(**{"merge_commit_sha": self.PREVIEW, "mergeable_state": "behind", "changed_files": 1,
                       "base": {"ref": "main", "sha": self.OLD, "repo": {"default_branch": "main"}},
                       "labels": [{"name": "owner-approved"}], **pull})
        extra = {
            f"/repos/{REPO}/issues/1/timeline": [*commits(SHA), label()],
            f"/repos/{REPO}/git/ref/heads/main": {"object": {"sha": self.LIVE}},
            f"/repos/{REPO}/git/commits/{self.PREVIEW}": {"parents": [{"sha": self.OLD}, {"sha": SHA}]},
            f"/repos/{REPO}/compare/{SHA}...{self.LIVE}": theirs,
            f"/repos/{REPO}/compare/{self.LIVE}...{SHA}": carry_diff(),
        }
        _, fake, result = run(routes(behind, [ok_run], [ai_ok, risk_ok], policy={"autoland": {"merge_deploys": True}}, extra=extra))
        return fake, result

    def test_update_goes_ahead_when_the_base_touched_none_of_the_files(self):
        fake, result = self.evaluate({"files": [{"filename": "docs/other.md"}, {"filename": "b.py", "previous_filename": "a.py"}]})
        self.assertEqual(result, "updated owner-approved branch with base")
        self.assertIn(UPDATE, fake.writes)
        body = [b["body"] for m, _, b in fake.writes if m == "POST" and b and "owner_approved_carry" in b.get("body", "")][0]
        carry = json.loads(body[len(al.STATE_MARK):body.index(" -->")])["owner_approved_carry"]
        self.assertEqual((carry["base_sha"], carry["patch_id"]), (self.LIVE, al.normalized_patch_id(carry_diff())))

    def test_it_waits_for_the_preview_when_that_cannot_be_shown(self):
        many = {"files": [{"filename": f"f{i}"} for i in range(300)]}
        for theirs in ({"files": [{"filename": "src/app.py"}]}, {"files": [{"filename": "x", "previous_filename": "src/app.py"}]},
                       many, {}, None):
            with self.subTest(theirs=str(theirs)[:40]):
                fake, result = self.evaluate(theirs)
                self.assertEqual(result, "wait")
                self.assertNotIn(UPDATE, fake.writes)
        fake, _ = self.evaluate({"files": []}, changed_files=2)
        self.assertNotIn(UPDATE, fake.writes, "an incomplete file list of the pull request proves nothing")


class ReviewWindowTests(unittest.TestCase):
    def evaluate(self, merged_diff):
        long_ago = al.iso(al.now() - al.timedelta(hours=2))
        pull = pr(head={"sha": H1, "ref": "feat/x", "repo": {"full_name": REPO}}, mergeable_state="clean",
                  base={"ref": "main", "sha": B1, "repo": {"default_branch": "main"}})
        data = routes(pull, comments=[state_comment({"ai_head": SHA, "ai_since": long_ago})], extra={
            f"/repos/{REPO}/commits/{H1}/check-runs": {"check_runs": [ok_run]},
            f"/repos/{REPO}/commits/{H1}/statuses": [ai_ok, risk_ok],
            f"/repos/{REPO}/commits/{H1}": merge(SHA, B1),
            f"/repos/{REPO}/compare/{B1}...{SHA}": carry_diff(),
            f"/repos/{REPO}/compare/{B1}...{H1}": merged_diff,
        })
        return run(data)[2]

    def test_a_base_update_of_the_same_diff_does_not_restart_the_window(self):
        self.assertTrue(self.evaluate(carry_diff(start=42)).startswith("merged"))

    def test_a_changed_diff_starts_a_new_window(self):
        self.assertEqual(self.evaluate(carry_diff(body=("-old", "+other"))), "wait")


def al_fake(data):
    from test_autoland import Fake
    return Fake(data)


def al_carry():
    from gates import owner_carry
    return owner_carry


if __name__ == "__main__":
    unittest.main()
