"""Offline coverage for closed branch cleanup via the standalone Coordinator CLI."""

import http.client
import tempfile
import unittest
import urllib.parse
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_autoland import Fake, REPO, SHA, al, b64, pr


SWEEP = ["--sweep-closed-branches"]
AT = al.parse_iso("2026-10-21T12:00:00Z")
OLD = al.iso(AT - timedelta(days=7))
RECENT = al.iso(AT - timedelta(days=7) + timedelta(seconds=1))
ROOT = f"/repos/{REPO}"
POLICY = f"{ROOT}/contents/.github/governance/policy.json"
ORG = "/repos/acme/.github/contents/.github/governance/autoland.json"
SIBLING = f"{ROOT}/contents/.github/governance/autoland.json"
LABELS = f"{ROOT}/issues/1/labels"
UNLABEL = f"{LABELS}/agentops%3Abranch-removed"
RESTORE = f"{ROOT}/git/refs"
REMOVED = {"name": "agentops:branch-removed"}
COMMENTS = f"{ROOT}/issues/1/comments"
BRANCH = f"{ROOT}/branches/feat%2Fx"


class SweepFake(Fake):
    def __init__(self):
        super().__init__({ORG: b64({"enabled": True}),
                          POLICY: b64({"autoland": {"closed_branch_grace_days": 7}}),
                          SIBLING: b64({"merge_deploys": False})})
        self.responses = {}
        self.after_delete = lambda: None
        self.last_link = ""
        self.search = {"incomplete_results": False, "total_count": 1, "items": []}
        self.related = {}
        self.reads = []
        self.result = (200, {"data": {"updateRefs": {"clientMutationId": None}}})
        self.pull = self.add(1, "feat/x")

    def add(self, n, ref):
        meta = {"default_branch": "main", "full_name": REPO, "node_id": "repo-id"}
        pull = pr(number=n, state="closed", merged=False, merged_at=None, closed_at=OLD, updated_at=OLD,
                  base={"repo": meta}, head={"ref": ref, "sha": SHA, "repo": meta.copy()})
        self.search["items"].append({"repository_url": ROOT, "number": n})
        self.routes[f"{ROOT}/pulls/{n}"] = pull
        self.routes[f"{ROOT}/issues/{n}/comments"] = []
        branch = f"{ROOT}/branches/{urllib.parse.quote(ref, safe='')}"
        self.routes[branch] = {"name": ref, "protected": False, "commit": {"sha": SHA}}
        self.related[f"acme:{ref}"] = [deepcopy(pull)]
        return pull

    def get(self, path):
        self.reads.append(path)
        url = urllib.parse.urlsplit(path)
        params = urllib.parse.parse_qs(url.query)
        if url.path == "/search/issues" and "is:closed" in params["q"][0]:
            return self.search
        if url.path == f"{ROOT}/pulls" and params.get("state") == ["all"]:
            return deepcopy(self.related.get(params["head"][0]))
        return deepcopy(super().get(path))

    def call(self, method, path, body=None, accept=None):
        response = super().call(method, path, body, accept)
        key = path.split("?")[0]
        if key in self.responses:
            if isinstance(self.responses[key], BaseException):
                raise self.responses[key]
            return self.responses[key]
        if path == LABELS:
            self.pull["labels"].append(REMOVED)
            return 200, deepcopy(self.pull["labels"])
        if path == "/graphql":
            self.after_delete()
            return self.result
        if path == RESTORE:
            return 201, {"ref": body["ref"], "object": {"sha": body["sha"]}}
        if path == UNLABEL:
            self.pull["labels"].remove(REMOVED)
        return response


class ClosedBranchTests(unittest.TestCase):
    def setUp(self):
        self.gh = SweepFake()
        self.pull = self.gh.pull
        self.logs = []
        self.coord = al.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_COORDINATOR_LOGIN": "coordinator"},
                                    token_fn=lambda role, owner: role, client=lambda token: self.gh,
                                    out=self.logs.append)

    def sweep(self):
        with (patch.object(al, "now", return_value=AT), patch.object(al, "load_config", return_value={}),
              patch.object(al, "Coordinator", return_value=self.coord), patch("builtins.print", self.logs.append)):
            self.assertEqual(al.main(SWEEP), 0)
        return self.gh.writes

    def kept(self):
        self.assertEqual(self.sweep(), [])

    def test_reconcile_never_sweeps(self):
        with (patch.object(al, "load_config", return_value={}),
              patch.object(al, "Coordinator", return_value=self.coord),
              patch.object(self.coord, "sweep_closed_branches") as sweep,
              patch.object(self.gh, "pages", return_value=[]) as pages):
            self.assertEqual(al.main([]), 0)
            sweep.assert_not_called()
            self.assertEqual(len(pages.call_args_list), 5)  # recent merges, builder PRs, weekly repairs, reverts, builder issues
            self.assertFalse(self.gh.reads or self.gh.writes)

    def test_targeted_mode_never_sweeps(self):
        with patch.object(al, "load_config", return_value={}), patch.object(al, "Coordinator") as factory:
            self.assertEqual(al.main([REPO, "1"]), 0)
            factory.return_value.targeted.assert_called_once_with(REPO, "1")
            factory.return_value.sweep_closed_branches.assert_not_called()

    def test_sweep_mode_only_and_dry_run_environment(self):
        with (patch.dict(al.os.environ, AGENTOPS_DRY_RUN="1"), patch.object(al, "load_config", return_value={}),
              patch.object(al, "Coordinator") as factory):
            self.assertEqual(al.main(SWEEP), 0)
            factory.assert_called_once_with({}, dry=True)
            factory.return_value.sweep_closed_branches.assert_called_once_with()
            factory.return_value.reconcile.assert_not_called()
            factory.return_value.targeted.assert_not_called()

    def test_invalid_modes_fail_before_loading_configuration(self):
        for args in (["--unknown"], SWEEP + ["extra"], [REPO], [REPO, "1", "extra"]):
            with self.subTest(args=args), patch.object(al, "load_config") as load:
                with self.assertRaises(SystemExit) as error:
                    al.main(args)
                self.assertTrue(error.exception.code)
                load.assert_not_called()

    def test_sweep_catches_configuration_and_constructor_errors(self):
        for source, error in (("load_config", OSError("private")), ("Coordinator", SystemExit("private"))):
            with (self.subTest(source=source), patch.object(al, "load_config", return_value={}),
                  patch.object(al, source, side_effect=error), patch("builtins.print") as log):
                self.assertEqual(al.main(SWEEP), 0)
                log.assert_called_once_with(f"closed branch sweep stopped ({type(error).__name__})")

    def test_delete_at_grace_boundary_and_comment_once_even_if_restored(self):
        label, delete, comment = self.sweep()
        self.assertEqual(label, ("POST", LABELS, {"labels": ["agentops:branch-removed"]}))
        self.assertEqual(self.gh.reads[-2], f"{ROOT}/pulls/1")
        self.assertTrue(self.gh.reads[-1].startswith(f"{ROOT}/pulls?state=all&"))
        self.assertEqual(delete[:2], ("POST", "/graphql"))
        self.assertIn("updateRefs(", delete[2]["query"])
        self.assertEqual(delete[2]["variables"]["input"], {
            "repositoryId": "repo-id",
            "refUpdates": [{"name": "refs/heads/feat/x", "beforeOid": SHA, "afterOid": "0" * 40}],
        })
        self.assertEqual(comment[:2], ("POST", COMMENTS))
        body = comment[2]["body"]
        self.assertIn("7 days closed", body)
        self.assertIn("Restore branch", body)
        self.gh.routes[COMMENTS].append({"user": {"type": "Bot", "login": "coordinator[bot]"}, "body": body})
        self.pull["labels"].clear()  # The marker alone must veto another attempt.
        self.assertEqual(self.sweep(), [label, delete, comment])

    def test_marker_with_incomplete_or_unverified_identity(self):
        for user in (None, {}, {"login": "coordinator[bot]"}, {"type": "User", "login": "coordinator"},
                     {"type": "Bot", "login": "someone[bot]"}):
            with self.subTest(user=user):
                self.gh.routes[COMMENTS] = [{"user": user, "body": al.BRANCH_REMOVED_MARK}]
                self.kept()

    def test_initial_state_and_merge_fields_independently_block(self):
        for field, value in (("state", "open"), ("merged", True), ("merged_at", OLD)):
            with self.subTest(field=field), patch.dict(self.pull, {field: value}):
                self.kept()

    def test_merged(self):
        self.pull.update(merged=True, merged_at=OLD)
        self.kept()

    def test_recent(self):
        self.pull["closed_at"] = RECENT
        self.gh.related["acme:feat/x"][0]["closed_at"] = RECENT
        self.kept()

    def test_outside_author(self):
        self.pull["user"] = {"login": "outside", "type": "User"}
        self.kept()

    def test_fork_with_same_branch(self):
        for field, value in (("full_name", "other/app"), ("node_id", "fork")):
            with self.subTest(field=field), patch.dict(self.pull["head"]["repo"], {field: value}):
                self.kept()

    def test_default_branch(self):
        for pull in (self.pull, self.gh.related["acme:feat/x"][0]):
            pull["base"]["repo"]["default_branch"] = "feat/x"
        self.kept()

    def test_protected(self):
        for value in (True, None, 0):
            with self.subTest(value=value):
                self.gh.routes[BRANCH]["protected"] = value
                self.kept()

    def test_mismatched_branch_name(self):
        self.gh.routes[BRANCH]["name"] = "feat/y"
        self.kept()

    def test_keep_patterns(self):
        for ref in ("main", "master", "release/1/x", "hotfix/x", "dependabot/pip/x",
                    "MASTER", "Release/1", "HotFix/x", "Dependabot/pip/x"):
            with self.subTest(ref=ref):
                self.gh.search["items"].clear()
                pull = self.gh.add(1, ref)
                pull["base"]["repo"]["default_branch"] = "trunk"
                self.gh.related[f"acme:{ref}"] = [deepcopy(pull)]
                self.kept()

    def test_dependency_bot_even_on_custom_branch(self):
        self.coord.authors.append(al.DEPENDABOT)
        self.pull["user"] = {"type": "Bot", "login": al.DEPENDABOT}
        self.kept()

    def test_tip_moved(self):
        self.gh.routes[BRANCH]["commit"]["sha"] = "b" * 40
        self.kept()

    def test_branch_gone(self):
        del self.gh.routes[BRANCH]
        self.kept()

    def test_other_open_pr(self):
        self.gh.related["acme:feat/x"].append(dict(self.pull, number=2, state="open",
                                                   closed_at=al.iso(AT - timedelta(days=9))))
        self.kept()

    def test_other_recently_updated_or_closed_pr(self):
        for field in ("updated_at", "closed_at"):
            with self.subTest(field=field):
                other = dict(self.pull, number=2, closed_at=al.iso(AT - timedelta(days=9)))
                other[field] = RECENT
                self.gh.related["acme:feat/x"] = [self.pull, other]
                self.kept()

    def test_older_inactive_pr_allows_deletion(self):
        other = dict(self.pull, number=2, closed_at=al.iso(AT - timedelta(days=9)))
        self.gh.related["acme:feat/x"].append(other)
        self.assertEqual(len(self.sweep()), 3)

    def test_opt_out(self):
        self.pull["labels"] = [{"name": "Keep-Branch"}]
        self.kept()

    def test_opt_in_absent(self):
        self.gh.routes[POLICY] = b64({"autoland": {"enabled": True}})
        self.kept()

    def test_configured_source_404(self):
        for path in (ORG, POLICY, SIBLING):
            with self.subTest(path=path), patch.dict(self.gh.responses, {path: (404, None)}):
                self.coord.overrides[REPO] = {"closed_branch_grace_days": 1}
                self.kept()

    def test_forbidden_source(self):
        self.gh.responses[ORG] = (403, None)
        self.kept()

    def test_empty_success_or_null_source(self):
        for data in (None, {}, {"content": ""}, b64(None), b64({}), b64([])):
            with self.subTest(data=data):
                self.gh.responses[ORG] = (200, data)
                self.kept()

    def test_empty_200_cannot_fall_back_to_alternate_layout(self):
        self.gh.responses[ORG] = (200, None)
        self.gh.routes[ORG.replace("/contents/.github/", "/contents/")] = b64({"enabled": True})
        self.kept()

    def test_alternate_policy_layout(self):
        for path in (ORG, POLICY, SIBLING):
            self.gh.routes[path.replace("/contents/.github/", "/contents/")] = self.gh.routes.pop(path)
        self.assertEqual(len(self.sweep()), 3)

    def test_missing_remote_overrides_contained_even_with_cached_policy(self):
        self.coord.overrides_repo = "acme/config"
        self.coord._remote_overrides = {REPO: {"enabled": True}}
        self.kept()
        self.assertEqual(self.logs, ["closed branch sweep stopped (SystemExit)"])

    def test_remote_overrides_are_read_for_this_decision(self):
        self.coord.overrides_repo = "acme/config"
        self.coord._remote_overrides = {REPO: {"closed_branch_grace_days": 1}}
        remote = "/repos/acme/config/contents/autoland/policy-overrides.json"
        self.gh.routes[remote] = b64({REPO: {"closed_branch_grace_days": 8}})
        self.kept()
        self.gh.routes[remote] = b64({REPO: {"closed_branch_grace_days": 7}})
        self.assertEqual(len(self.sweep()), 3)

    def test_invalid_emergency_override_evidence(self):
        for bad in ('{}', '{"acme/app": null}', '{"acme/app": {}, "ACME/App": {}}'):
            with self.subTest(raw=bad):
                self.coord.cfg["AGENTOPS_POLICY_OVERRIDES"] = bad
                self.kept()

    def test_invalid_grace_disables_sweep(self):
        for days in (0, -1, True, None, "invalid", 0.5):
            with self.subTest(days=days):
                self.gh.routes[POLICY] = b64({"autoland": {"closed_branch_grace_days": days}})
                self.kept()

    def test_unreadable_policy_does_not_enable_defaults(self):
        for invalid in (b'{"autoland":', b'{"enabled": NaN}', b'{"autoland": {}, "autoland": {}}'):
            with self.subTest(invalid=invalid):
                self.gh.routes[ORG] = b64(invalid)
                self.kept()

    def test_policy_and_owner_override(self):
        self.gh.routes[POLICY] = b64({"autoland": {"closed_branch_grace_days": 8}})
        self.kept()
        self.coord.overrides[REPO] = {"closed_branch_grace_days": 1}
        self.assertEqual(len(self.sweep()), 3)

    def test_disabled_repository(self):
        self.gh.routes[SIBLING] = b64({"enabled": False})
        self.kept()

    def test_reopened_or_changed_after_discovery(self):
        for changes in ({"state": "open"}, {"closed_at": RECENT}, {"merged_at": OLD},
                        {"labels": [{"name": "keep-branch"}]}, {"head": dict(self.pull["head"], sha="b" * 40)}):
            with self.subTest(changes=changes):
                self.gh.related["acme:feat/x"] = [dict(self.pull, **changes)]
                self.kept()

    def test_head_listing_identity_fields(self):
        row = self.gh.related["acme:feat/x"][0]
        for target, change in ((row["head"], {"ref": "other"}), (row["head"]["repo"], {"node_id": "fork"}),
                               (row["base"]["repo"], {"default_branch": "other"})):
            with self.subTest(change=change), patch.dict(target, change):
                self.kept()

    def test_short_page_with_link(self):
        self.gh.last_link = 'next'
        self.kept()

    def test_missing_or_truncated_head_listing(self):
        for listing in (None, [], [self.pull] * 20):
            with self.subTest(listing=listing):
                self.gh.related["acme:feat/x"] = listing
                self.kept()

    def test_listing_and_protection_lookup_errors(self):
        get = self.gh.get
        for prefix in ("/search/issues", BRANCH, f"{ROOT}/pulls?", COMMENTS):
            def fail(path):
                if path.startswith(prefix):
                    raise al.ApiError("failed")
                return get(path)
            with self.subTest(prefix=prefix), patch.object(self.gh, "get", fail):
                self.kept()

    def test_incomplete_search_or_unknown_protection(self):
        self.gh.search["incomplete_results"] = True
        self.kept()
        self.gh.search["incomplete_results"] = False
        del self.gh.routes[BRANCH]["protected"]
        self.kept()

    def test_full_comment_page_cannot_rule_out_an_earlier_removal(self):
        self.gh.routes[COMMENTS] = [{"user": {"type": "User"}, "body": "note"}] * 100
        self.kept()

    def test_label_write_must_be_confirmed(self):
        for response in ((403, [REMOVED]), (200, []), (200, None), (200, [{"name": "other"}]),
                         (200, [REMOVED, {"name": "keep-branch"}])):
            with self.subTest(response=response):
                self.gh.responses[LABELS] = response
                self.gh.writes.clear()
                self.assertEqual([w[1] for w in self.sweep()], [LABELS])

    def test_already_labelled(self):
        self.pull["labels"] = [{"name": "AgentOps:Branch-Removed"}]
        self.kept()

    def test_failed_delete_is_not_retried_or_announced(self):
        self.gh.search["items"] *= 2
        success = self.gh.result[1]
        for result in ((403, success), (404, None), (200, dict(success, errors=[{"message": "tip changed"}])),
                       (200, None), (200, {"data": {"updateRefs": "failed"}}),
                       (200, {"data": {"updateRefs": None}}), (200, {"data": {"updateRefs": {}}})):
            with self.subTest(result=result):
                self.gh.result = result
                self.gh.writes.clear()
                self.pull["labels"].clear()
                self.sweep()
                self.assertEqual(self.pull["labels"], [REMOVED])
                self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql"])

    def test_comment_failure_and_manual_restore_do_not_trigger_retry(self):
        self.gh.responses[COMMENTS] = (403, None)
        self.sweep()
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", COMMENTS])

    def test_lost_delete_response_leaves_label_and_no_comment(self):
        def interrupt():
            raise http.client.IncompleteRead(b"private")
        self.gh.after_delete = interrupt
        self.sweep()
        self.assertEqual(self.pull["labels"], [REMOVED])
        self.assertEqual(self.logs, ["closed branch sweep stopped (IncompleteRead)"])
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql"])
        self.assertIn("1 skipped", self.logs[-1])

    def restored(self):
        writes = self.sweep()
        self.assertEqual([w[1] for w in writes], [LABELS, "/graphql", RESTORE, UNLABEL])
        self.assertEqual(writes[2], ("POST", RESTORE, {"ref": "refs/heads/feat/x", "sha": SHA}))
        self.assertEqual(writes[3][0], "DELETE")
        self.assertEqual(self.pull["labels"], [])
        self.assertTrue(any("Closed branch sweep: 1 restored" in line for line in self.logs))

    def test_reopened_after_delete(self):
        self.gh.after_delete = lambda: self.pull.update(state="open")
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            with patch.dict(al.os.environ, GITHUB_STEP_SUMMARY=str(summary)):
                self.restored()
            self.assertIn("Closed branch sweep: 1 restored", summary.read_text())

    def test_restoration_count_survives_later_failure(self):
        self.gh.after_delete = lambda: self.pull.update(state="open")
        self.gh.search["items"].append({})
        self.restored()
        self.assertEqual(self.logs[-1], "closed branch sweep stopped (KeyError)")

    def test_merged_after_delete(self):
        self.gh.after_delete = lambda: self.pull.update(merged=True)
        self.restored()

    def test_new_open_pr_after_delete(self):
        other = dict(self.pull, number=2, state="open", closed_at=al.iso(AT - timedelta(days=9)))
        self.gh.after_delete = lambda: self.gh.related["acme:feat/x"].append(other)
        self.restored()

    def test_opt_out_after_delete(self):
        self.gh.after_delete = lambda: self.pull["labels"].append({"name": "Keep-Branch"})
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", RESTORE, UNLABEL])
        self.assertEqual(self.pull["labels"], [{"name": "Keep-Branch"}])

    def test_post_check_read_failure(self):
        def interrupt():
            self.gh.get = unittest.mock.Mock(side_effect=http.client.IncompleteRead(b"private"))
        self.gh.after_delete = interrupt
        self.restored()

    def test_post_check_incomplete_listing(self):
        related = self.gh.related.copy()
        self.gh.after_delete = lambda: self.gh.related.clear()
        self.restored()

        self.gh.related = related
        self.gh.after_delete = lambda: None
        self.gh.writes.clear()
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", COMMENTS])

    def test_second_post_check_read_raises(self):
        get = self.gh.get

        def fail_listing(path):
            if path.startswith(f"{ROOT}/pulls?"):
                raise TimeoutError("private")
            return get(path)

        self.gh.after_delete = lambda: setattr(self.gh, "get", fail_listing)
        self.restored()
        self.assertNotIn("private", str(self.logs))

    def test_missing_pr_after_delete_goes_directly_to_restore(self):
        self.gh.after_delete = lambda: self.gh.routes.pop(f"{ROOT}/pulls/1")
        self.restored()
        self.assertEqual(self.gh.reads[-1], f"{ROOT}/pulls/1")

    def test_changed_head_after_delete_restores_original_sha(self):
        self.gh.after_delete = lambda: self.pull["head"].update(sha="b" * 40)
        self.restored()

    def test_post_check_base_exception(self):
        self.gh.after_delete = lambda: setattr(self.gh, "get", unittest.mock.Mock(side_effect=SystemExit("private")))
        self.restored()
        self.assertNotIn("private", str(self.logs))

    def test_manual_restore_after_failed_restore_is_not_swept_again(self):
        branch = self.gh.routes[BRANCH]
        related = self.gh.related.copy()

        def delete_then_fail_post_check():
            self.gh.routes.pop(BRANCH)
            self.gh.related.clear()

        self.gh.after_delete = delete_then_fail_post_check
        self.gh.responses[RESTORE] = (503, {"message": "private"})
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", RESTORE])
        self.assertEqual(self.pull["labels"], [REMOVED])
        self.assertNotIn(BRANCH, self.gh.routes)

        self.gh.routes[BRANCH] = branch  # Owner restores the original SHA.
        self.gh.related = related
        self.gh.writes.clear()
        self.kept()
        self.assertIn("1 skipped", self.logs[-1])

    def test_unconfirmed_restore_keeps_attempt_label(self):
        self.gh.after_delete = lambda: self.pull.update(merged=True)
        self.gh.responses[RESTORE] = (201, {"ref": "refs/heads/feat/x", "object": {"sha": "b" * 40}})
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", RESTORE])
        self.assertEqual(self.pull["labels"], [REMOVED])
        self.assertTrue(any("ERROR" in line and SHA in line for line in self.logs))

    def assert_restore_failure(self, response):
        self.gh.after_delete = lambda: self.pull.update(state="open")
        self.gh.responses[RESTORE] = response
        self.gh.search["items"].append({"repository_url": "/repos/acme/other", "number": 2})
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", RESTORE])
        self.assertEqual(self.pull["labels"], [REMOVED])
        self.assertIn("/repos/acme/other/pulls/2", self.gh.reads)
        self.assertTrue(any("ERROR" in line and REPO + "#1" in line and SHA in line for line in self.logs))
        self.assertNotIn("private", str(self.logs))
        self.assertIn("1 restore failed", self.logs[-1])

    def test_failed_restore_logs_recovery_details_and_continues(self):
        self.assert_restore_failure((422, {"message": "private"}))

    def test_restore_exception_logs_recovery_details_and_continues(self):
        self.assert_restore_failure(SystemExit("private"))

    def test_unlabel_exception_cannot_undo_restore_or_stop_run(self):
        self.gh.after_delete = lambda: self.pull.update(state="open")
        self.gh.responses[UNLABEL] = OSError("private")
        self.gh.search["items"].append({"repository_url": "/repos/acme/other", "number": 2})
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", RESTORE, UNLABEL])
        self.assertIn("/repos/acme/other/pulls/2", self.gh.reads)
        self.assertNotIn("private", str(self.logs))
        self.assertIn("1 restored", self.logs[-1])

    def test_comment_exception_preserves_removal_and_skip_summary(self):
        self.gh.responses[COMMENTS] = OSError("private")
        self.gh.search["items"] *= 2
        self.assertEqual([w[1] for w in self.sweep()], [LABELS, "/graphql", COMMENTS])
        self.assertIn("1 removed, 1 skipped", self.logs[-1])
        self.assertNotIn("private", str(self.logs))

    def test_sweep_exceptions_stop_sweep_only(self):
        for err in (SystemExit("private"), http.client.IncompleteRead(b"private"), OSError("private"),
                    al.ApiError("private"), RuntimeError("private"), BaseException("private")):
            with self.subTest(kind=type(err)), patch.object(self.coord, "policy", side_effect=err):
                self.logs.clear()
                self.gh.search["items"] *= 2
                self.gh.reads.clear()
                self.kept()
                self.assertEqual(self.gh.reads.count(f"{ROOT}/pulls/1"), 1)
                self.assertEqual(self.logs, [f"closed branch sweep stopped ({type(err).__name__})"])

    def test_empty_search_caps_owners_and_requests(self):
        self.coord.owners = ["alpha", "beta", "gamma", "delta"]
        self.gh.search.update(total_count=1000, items=[])
        self.kept()
        self.assertEqual(len(self.gh.reads), 2 * al.SWEEP_MAX_OWNERS)

    def test_dry_run(self):
        self.coord.dry = True
        self.kept()
        self.assertTrue(any("would delete closed head feat/x" in line for line in self.logs))

    def test_deletion_cap(self):
        for n in range(2, 5):
            self.gh.add(n, f"feat/{n}")
        self.assertEqual(sum(w[1] == "/graphql" for w in self.sweep()), 1)

    def test_inspection_cap(self):
        self.gh.add(2, "feat/2")
        self.pull["merged"] = True
        self.kept()
        self.assertNotIn(f"{ROOT}/pulls/2", self.gh.reads)
        with patch.object(al, "now", return_value=AT + timedelta(days=1)):
            self.coord.sweep_closed_branches()
        self.assertIn(f"{ROOT}/pulls/2", self.gh.reads)

    def test_run_cap_across_owners(self):
        self.coord.owners = ["alpha", "beta"]
        first = [{"repository_url": "/repos/alpha/app", "number": 1}]
        second = [{"repository_url": f"/repos/beta/app{n}", "number": n} for n in (2, 3)]
        with patch.object(self.coord, "closed_candidates", side_effect=[first, second]):
            self.kept()
        self.assertEqual(self.gh.reads, ["/repos/alpha/app/pulls/1", "/repos/beta/app2/pulls/2"])

    def test_rotation_reaches_later_search_pages(self):
        self.gh.search["total_count"] = al.SWEEP_PAGE_SIZE + 1
        self.coord.closed_candidates(self.gh, "acme", AT, 1)
        self.assertIn("&page=2", self.gh.reads[-1])
