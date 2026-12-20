"""Exercise native push evidence and unattended signals through their public APIs."""
import unittest

from gates.notification_tier import (
    detect_unattended_agent,
    is_funds_path_repo,
    matches_unattended_funds_deny_list,
    verify_supervised_push_proof,
)
from tests.test_notification_tiers import REPO, SHA, SHA2


PR = {"head": {"ref": "topic", "sha": SHA}}
BUILDER = {"type": "Bot", "login": "cgl-agent-builder[bot]"}
AUTOFIX = {"type": "Bot", "login": "agentops-autofix[bot]"}
OWNER = {"type": "User", "login": "owner"}
EARLIER = "2026-01-01T00:00:00Z"
LATER = "2026-01-01T00:00:02Z"


def push(actor=BUILDER, **overrides):
    return {
        "activity_type": "push", "ref": "refs/heads/topic", "after": SHA,
        "id": 10, "timestamp": "2026-01-01T00:00:01Z", "actor": actor, **overrides,
    }


def claim(user, agent="actions-autofix@ci"):
    return {"user": user, "body": '<!-- agentops-claim {"agent":"' + agent + '"} -->'}


class SupervisionProofTests(unittest.TestCase):
    def check(self, events, verified, actor=None, *, pr=PR, **kwargs):
        ok, _, login = verify_supervised_push_proof(pr, events, **kwargs)
        self.assertIs(ok, verified, events)
        self.assertEqual(login, actor, events)

    def test_needs_full_head_identity_and_native_push_list(self):
        for pr in (None, {}, {"head": {"sha": SHA}}, {"head": {"ref": "topic", "sha": SHA[:7]}}):
            with self.subTest(pr=pr):
                self.check([push()], False, pr=pr)
        for events in ([], None, (push(),), [None, push()], [push(activity_type="branch_deletion")],
                       [push(ref="refs/heads/other")], [push(after=SHA2)], [push(), push(ref=None)]):
            with self.subTest(events=events):
                self.check(events, False)
        self.check([push(activity_type="branch_deletion"), push(activity_type="branch_creation")],
                   True, BUILDER["login"])

    def test_actor_role_and_identity_are_both_required(self):
        self.check([push()], True, BUILDER["login"])
        self.check([push(OWNER)], True, "owner", owner_login=" OWNER ")
        self.check([push(OWNER)], False, "owner")
        self.check([push(dict(OWNER, type="Bot"))], False, "owner", owner_login="owner")
        self.check([push(dict(BUILDER, type="User"))], False, BUILDER["login"])
        self.check([push(dict(BUILDER, login="[bot]"))], False, "[bot]")
        self.check([push(AUTOFIX)], False, AUTOFIX["login"], builder_login=AUTOFIX["login"],
                   pol={"unattended_authors": ["other"]})
        self.check([push()], False, BUILDER["login"], pol={"unattended_authors": ["app/cgl-agent-builder"]})
        for actor in (None, {}, {"type": "Bot"}, {"login": "owner"}, dict(OWNER, type="Organization")):
            with self.subTest(actor=actor):
                self.check([push(actor)], False, owner_login="owner")

    def test_latest_head_push_wins_independent_of_response_order(self):
        old = push(AUTOFIX, timestamp=EARLIER, id=20)
        for events in ([old, push()], [push(), old]):
            self.check(events, True, BUILDER["login"])
        self.check([push(AUTOFIX, timestamp=LATER), push()], False, AUTOFIX["login"])
        # A single head push needs no tie-breaker.
        self.check([push(id=None)], True, BUILDER["login"])
        for timestamp in (None, "bad", "2026-01-01T00:00:00"):
            self.check([push(), push(timestamp=timestamp)], False)

    def test_same_second_head_repush_requires_unique_integer_ids(self):
        self.check([push(OWNER, id=9), push()], True, BUILDER["login"], owner_login="owner")
        self.check([push(), push(OWNER, id=11)], True, "owner", owner_login="owner")
        for events in ([push(AUTOFIX, id=9), push()], [push(), push(AUTOFIX, id=9)]):
            self.check(events, True, BUILDER["login"])
        self.check([push(), push(AUTOFIX, id=11, activity_type="force_push")], False, AUTOFIX["login"])
        for event_id in (10, None, "11", True):
            with self.subTest(event_id=event_id):
                self.check([push(), push(OWNER, id=event_id)], False, owner_login="owner")

    def test_unrelated_or_older_events_cannot_hide_a_later_push(self):
        history = [
            push(activity_type="branch_deletion"),
            push(ref="refs/heads/other", after=SHA2),
            push(after=SHA2, timestamp=EARLIER),
            push(after=SHA2, id=9),
            push(),
        ]
        self.check(history, True, BUILDER["login"])
        self.check(history + [push(AUTOFIX, after=SHA2, timestamp=LATER)], False, AUTOFIX["login"])

    def test_incomplete_head_cannot_be_proved_by_an_equally_incomplete_event(self):
        self.check([push(ref="refs/heads/")], False, pr={"head": {"sha": SHA}})
        self.check([push(after=SHA[:7])], False, pr={"head": {"ref": "topic", "sha": SHA[:7]}})

    def test_later_branch_activity_needs_order_and_actor(self):
        for changes in ({"timestamp": LATER}, {"id": 11}):
            self.check([push(), push(AUTOFIX, after=SHA2, **changes)], False, AUTOFIX["login"])
        for changes in ({"timestamp": EARLIER}, {"id": 9}, {"activity_type": "branch_deletion"}):
            self.check([push(AUTOFIX, after=SHA2, **changes), push()], True, BUILDER["login"])
        for changes in ({"timestamp": None}, {"id": None}, {"id": 10}, {"timestamp": LATER, "actor": None}):
            self.check([push(), push(after=SHA2, **changes)], False)
        self.check([push(id=None), push(after=SHA2, id=11)], False)
        self.check([push(), push(OWNER, after=SHA2, timestamp=LATER)], True, BUILDER["login"])

    def test_activity_on_another_ref_matters_only_for_pr_commits(self):
        other = push(AUTOFIX, ref="refs/heads/other", after=SHA2, timestamp=LATER)
        self.check([other, push()], True, BUILDER["login"], pr_commit_shas=[SHA])
        self.check([other, push()], False, AUTOFIX["login"], pr_commit_shas=[SHA2.upper()])
        self.check([push(), dict(other, ref=None)], False, pr_commit_shas=[SHA2])
        self.check([push(), dict(other, ref=None)], True, BUILDER["login"], pr_commit_shas=[SHA])
        self.check([push(), dict(other, after="short")], True, BUILDER["login"], pr_commit_shas=["short"])


class UnattendedTests(unittest.TestCase):
    def test_policy_signals_are_independent_and_deduplicated(self):
        pol = {
            "unattended_authors": ["helper"], "unattended_labels": ["queued"],
            "unattended_branch_prefixes": ["queue/", "queue/fix"],
            "unattended_claim_prefixes": ["worker@"],
        }
        user = {"type": "Bot", "login": "helper[bot]"}
        cases = (
            ({"user": user}, [], "author:helper[bot]"),
            ({"head": {"ref": "Queue/fix"}}, [], "branch:Queue/fix"),
            ({"labels": [{"name": "Queued"}]}, [], "label:Queued"),
            ({"labels": ["Queued", {"name": "Queued"}]}, [], "label:Queued"),
            ({}, [claim(BUILDER, "Worker@ci")] * 2, "claim:Worker@ci"),
        )
        for pr, comments, signal in cases:
            with self.subTest(signal=signal):
                self.assertEqual(detect_unattended_agent(pr, comments, pol=pol), (True, [signal]))
        self.assertEqual(detect_unattended_agent({"user": dict(user, type="User")}, pol=pol), (False, []))
        self.assertEqual(detect_unattended_agent({"labels": ["routine", {"name": "docs"}]}, pol=pol),
                         (False, []))

    def test_only_well_formed_claims_from_known_bots_count(self):
        valid = claim(BUILDER)
        ignored = [
            None, claim(OWNER), claim(dict(BUILDER, type="User")), claim(dict(BUILDER, login="other")),
            dict(valid, body="quote " + valid["body"]), dict(valid, body=valid["body"][:-4]),
            dict(valid, body=valid["body"].replace("agentops-claim", "unrelated-note")),
            dict(valid, body="<!-- agentops-claim invalid -->"), claim(BUILDER, "manual"),
        ]
        self.assertEqual(detect_unattended_agent(PR, ignored), (False, []))
        self.assertEqual(detect_unattended_agent(PR, ignored + [valid], push_activity=[push()]),
                         (True, ["claim:actions-autofix@ci"]))

    def test_autofix_claim_needs_positive_head_evidence_to_be_ignored(self):
        for pr, activity in (
            (PR, None), (PR, []), (PR, (push(),)), (PR, [push(after=SHA2)]),
            (PR, [push(ref="refs/heads/other")]), (PR, [push(), push(None, after=SHA2)]),
            (PR, [push(), push(AUTOFIX, after=SHA2, timestamp=EARLIER)]),
            ({"head": {"ref": "topic", "sha": "short"}}, [push(after="short")]),
            ({"head": {"sha": SHA}}, [push(ref="refs/heads/")]),
        ):
            with self.subTest(pr=pr, activity=activity):
                self.assertTrue(detect_unattended_agent(pr, [claim(AUTOFIX)], push_activity=activity)[0])
        ignored = [push(AUTOFIX, activity_type="branch_deletion"), push()]
        self.assertEqual(detect_unattended_agent(PR, [claim(AUTOFIX)], push_activity=ignored), (False, []))
        self.assertEqual(detect_unattended_agent(PR, [claim(AUTOFIX), claim(BUILDER)], push_activity=[push()]),
                         (True, ["claim:actions-autofix@ci"]))

    def test_autofix_claim_tracks_pr_commits_on_other_refs(self):
        def detected(event, commits):
            return detect_unattended_agent(PR, [claim(AUTOFIX)], push_activity=[event, push()],
                                           pr_commit_shas=commits)[0]

        other = push(AUTOFIX, after=SHA2, ref="refs/heads/other")
        self.assertFalse(detected(other, [SHA]))
        self.assertTrue(detected(other, [SHA2]))
        self.assertFalse(detected(dict(other, ref=None), [SHA]))
        self.assertTrue(detected(push(ref=None, after=SHA2), [SHA2]))


class FundsScopeTests(unittest.TestCase):
    def test_custom_deny_paths_extend_builtins_without_matching_siblings(self):
        for path in ("src/app.py", "src", "main.py", "lib/orderRouter.py", "lib/legacyRuntimeControl.py"):
            self.assertTrue(matches_unattended_funds_deny_list(path, ["src"]))
        for path in ("", "  ", "src2/app.py", "docs/guide.md"):
            self.assertFalse(matches_unattended_funds_deny_list(path, ["src"]))

    def test_repo_name_excludes_org_and_policy_needs_nonblank_paths(self):
        self.assertFalse(is_funds_path_repo("payments/app", None))
        self.assertTrue(is_funds_path_repo("payments", None))
        self.assertTrue(is_funds_path_repo("acme/orderRouter", None))
        self.assertTrue(is_funds_path_repo("acme/LegacyRuntimeControl", {}))
        self.assertTrue(is_funds_path_repo(REPO, {"funds_path_repo": True}))
        for key in ("funds_paths", "unattended_funds_deny_paths"):
            self.assertTrue(is_funds_path_repo(REPO, {key: ["src"]}))
            self.assertFalse(is_funds_path_repo(REPO, {key: [" "]}))
