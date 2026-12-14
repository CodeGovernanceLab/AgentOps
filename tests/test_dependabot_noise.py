"""Tests for Dependabot card-noise reduction (D1/D2) and governance batch summary (D3)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import unittest

from gates.dependabot_noise import (
    classify_dependabot_major_dev_build,
    evaluate_dependabot_trusted_action_bump,
    parse_dependabot_trusted_action_patch,
    record_dev_major_failure,
    verify_action_release_tag,
)
from gates.governance_batch import build_governance_batch_messages, governance_batch_fingerprint

ROOT = Path(__file__).resolve().parent.parent


def _load_autoland():
    path = ROOT / "bin" / "agentops-autoland"
    loader = importlib.machinery.SourceFileLoader("agentops_autoland_dnoise", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


OLD_SHA = "1" * 40
NEW_SHA = "a" * 40
TAG_OBJ_SHA = "b" * 40


class FakeGH:
    def __init__(self, responses: dict | None = None):
        self.responses = dict(responses or {})
        self.calls: list[tuple] = []

    def get(self, path: str):
        self.calls.append(("GET", path))
        val = self.responses.get(path)
        if isinstance(val, Exception):
            raise val
        return val

    def pages(self, path: str):
        self.calls.append(("PAGES", path))
        val = self.responses.get(path)
        if isinstance(val, Exception):
            raise val
        return val if val is not None else []

    def req(self, method: str, path: str, body=None):
        self.calls.append((method, path, body))
        key = (method, path)
        if key in self.responses:
            return self.responses[key]
        if method == "PUT" and path.endswith("/merge"):
            return 200, {"sha": NEW_SHA}
        return 200, {}


class DependabotTrustedActionPinTests(unittest.TestCase):
    def test_pure_trusted_action_sha_plus_version_comment_verified_via_annotated_tag(self) -> None:
        wf_text = (
            "name: CI\n"
            "on: [push]\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            f"      - uses: actions/checkout@{NEW_SHA} # v7.0.1\n"
        )
        patch = (
            "@@ -8,2 +8,2 @@\n"
            "     steps:\n"
            f"-      - uses: actions/checkout@{OLD_SHA} # v6.0.1\n"
            f"+      - uses: actions/checkout@{NEW_SHA} # v7.0.1\n"
        )
        gh = FakeGH(
            {
                "/repos/actions/checkout/releases?per_page=100": [
                    {"tag_name": "v7.0.1", "draft": False},
                ],
                "/repos/actions/checkout/git/ref/tags/v7.0.1": {
                    "object": {"type": "tag", "sha": TAG_OBJ_SHA},
                },
                f"/repos/actions/checkout/git/tags/{TAG_OBJ_SHA}": {
                    "object": {"type": "commit", "sha": NEW_SHA},
                },
            }
        )
        res = evaluate_dependabot_trusted_action_bump(
            gh,
            "Org/Repo",
            {"changed_files": 1},
            [{"filename": ".github/workflows/ci.yml", "status": "modified", "patch": patch, "additions": 1, "deletions": 1, "changes": 2}],
            {".github/workflows/ci.yml": wf_text},
            is_verified_dependabot=True,
        )
        self.assertTrue(res["matched"])
        self.assertTrue(res["eligible"])
        self.assertIn("actions/checkout@v7.0.1", res["reason"])

    def test_extra_byte_or_untrusted_action_rejected_to_normal_tiering(self) -> None:
        wf_text = f"jobs:\n  t:\n    steps:\n      - uses: actions/checkout@{NEW_SHA} # v7.0.1 extra\n"
        patch = (
            "@@ -3,2 +3,2 @@\n"
            "     steps:\n"
            f"-      - uses: actions/checkout@{OLD_SHA} # v6.0.1\n"
            f"+      - uses: actions/checkout@{NEW_SHA} # v7.0.1 extra\n"
        )
        ok, _, why = parse_dependabot_trusted_action_patch(patch, wf_text.splitlines())
        self.assertFalse(ok)
        self.assertIn("comment", why)

        untrusted_wf = f"jobs:\n  t:\n    steps:\n      - uses: thirdparty/action@{NEW_SHA} # v2.0.0\n"
        untrusted_patch = (
            "@@ -3,2 +3,2 @@\n"
            "     steps:\n"
            f"-      - uses: thirdparty/action@{OLD_SHA} # v1.0.0\n"
            f"+      - uses: thirdparty/action@{NEW_SHA} # v2.0.0\n"
        )
        ok2, _, why2 = parse_dependabot_trusted_action_patch(untrusted_patch, untrusted_wf.splitlines())
        self.assertFalse(ok2)
        self.assertIn("trusted_actions", why2)

    def test_unverified_sha_or_draft_release_fails_closed(self) -> None:
        gh = FakeGH(
            {
                "/repos/actions/checkout/releases?per_page=100": [
                    {"tag_name": "v7.0.1", "draft": True},
                    {"tag_name": "v7.0.0", "draft": False},
                ],
                "/repos/actions/checkout/git/ref/tags/v7.0.0": {
                    "object": {"type": "commit", "sha": OLD_SHA},
                },
            }
        )
        ok, why = verify_action_release_tag(gh, "actions/checkout", NEW_SHA, "v7.0.1")
        self.assertFalse(ok)
        self.assertIn("not a verified release tag", why)

        wf_text = f"jobs:\n  t:\n    steps:\n      - uses: actions/checkout@{NEW_SHA} # v7.0.1\n"
        patch = (
            "@@ -3,2 +3,2 @@\n"
            "     steps:\n"
            f"-      - uses: actions/checkout@{OLD_SHA} # v6.0.1\n"
            f"+      - uses: actions/checkout@{NEW_SHA} # v7.0.1\n"
        )
        res = evaluate_dependabot_trusted_action_bump(
            gh,
            "Org/Repo",
            {"changed_files": 1},
            [{"filename": ".github/workflows/ci.yml", "status": "modified", "patch": patch, "additions": 1, "deletions": 1, "changes": 2}],
            {".github/workflows/ci.yml": wf_text},
            is_verified_dependabot=True,
        )
        self.assertTrue(res["matched"])
        self.assertFalse(res["eligible"])


class DependabotDevMajorTests(unittest.TestCase):
    def test_dev_dependencies_major_bump_classified_as_dev_build(self) -> None:
        pkg = {
            "dependencies": {"express": "^4.19.0"},
            "devDependencies": {"vite": "^7.0.0", "knip": "^6.0.0"},
        }
        patch = (
            "@@ -3,3 +3,3 @@\n"
            '   "devDependencies": {\n'
            '-    "vite": "^6.0.0",\n'
            '+    "vite": "^7.0.0",\n'
        )
        ok, reason = classify_dependabot_major_dev_build(
            {"changed_files": 2, "title": "Bump vite from 6.0.0 to 7.0.0"},
            [
                {"filename": "package.json", "status": "modified", "patch": patch, "additions": 1, "deletions": 1, "changes": 2},
                {"filename": "package-lock.json", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b", "additions": 1, "deletions": 1, "changes": 2},
            ],
            {"package.json": json.dumps(pkg, indent=2)},
        )
        self.assertTrue(ok, reason)
        self.assertIn("vite", reason)

    def test_runtime_dependency_or_funds_path_stays_normal_tiering(self) -> None:
        pkg = {
            "dependencies": {"express": "^5.0.0"},
            "devDependencies": {"vite": "^6.0.0"},
        }
        patch = (
            "@@ -2,2 +2,2 @@\n"
            '-    "express": "^4.19.0"\n'
            '+    "express": "^5.0.0"\n'
        )
        ok, reason = classify_dependabot_major_dev_build(
            {"changed_files": 1, "title": "Bump express from 4.19.0 to 5.0.0"},
            [{"filename": "package.json", "status": "modified", "patch": patch, "additions": 1, "deletions": 1, "changes": 2}],
            {"package.json": json.dumps(pkg, indent=2)},
        )
        self.assertFalse(ok)
        self.assertIn("runtime dependency", reason)

        ok_funds, reason_funds = classify_dependabot_major_dev_build(
            {"changed_files": 1, "title": "Bump vite"},
            [{"filename": "src/interactive_brokers_platform/application/order.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b", "changes": 2}],
            {},
        )
        self.assertFalse(ok_funds)
        self.assertIn("funds-path", reason_funds)

    def test_dev_major_needs_fix_then_daily_digest_after_two_failures(self) -> None:
        st: dict = {}
        c1, d1 = record_dev_major_failure(st, "111111111111", "fp1", threshold=2)
        self.assertEqual((c1, d1), (1, False))
        # Same head+fp does not double-count.
        c1_dup, d1_dup = record_dev_major_failure(st, "111111111111", "fp1", threshold=2)
        self.assertEqual((c1_dup, d1_dup), (1, False))
        # Second distinct failure escalates to daily digest.
        c2, d2 = record_dev_major_failure(st, "222222222222", "fp2", threshold=2)
        self.assertEqual((c2, d2), (2, True))

    def test_autoland_needs_fix_routes_dev_major_to_agent_then_daily_digest(self) -> None:
        mod = _load_autoland()
        al = mod.Coordinator.__new__(mod.Coordinator)
        al.dry = False
        al.fix_callback_url = ""
        al.out = lambda *_a, **_kw: None
        al.say = lambda repo, n, msg: f"{repo}#{n}: {msg}"
        al.act = lambda gh, method, path, body=None: (200, {})
        labeled: list[tuple[list[str], list[str]]] = []
        al.label = lambda gh, repo, n, labels, add=(), remove=(): labeled.append((list(add), list(remove)))
        saved: list[tuple[dict, str]] = []
        al.save_state = lambda gh, repo, n, cid, st, msg: saved.append((dict(st), msg))
        al._maybe_notify_fix = lambda *_a, **_kw: False
        al._is_dependabot_dev_build_major = lambda *_a, **_kw: (True, "devDependencies only (knip)", [])

        pr1 = {"user": {"login": "dependabot[bot]"}, "head": {"sha": "1" * 40}, "title": "Bump knip from 5 to 6"}
        pol = {"lease_hours": 12, "stuck": {"max_attempts": 5, "max_hours": 24, "repeat": 3}}
        st: dict = {}

        out1 = al.needs_fix(
            FakeGH(), "Org/Repo", 7, pr1, set(), None, st, pol, ["check test: failure"],
            context={"pr": pr1, "dependabot_kind": "major"},
        )
        self.assertIn("dev/build major needs fix (1/2)", out1)
        self.assertEqual(labeled[-1], (["agent:needs-fix"], ["needs-human"]))
        self.assertNotIn("urgency", st)

        pr2 = {"user": {"login": "dependabot[bot]"}, "head": {"sha": "2" * 40}, "title": "Bump knip from 5 to 6"}
        out2 = al.needs_fix(
            FakeGH(), "Org/Repo", 7, pr2, {"agent:needs-fix"}, None, st, pol, ["check test: failure 2"],
            context={"pr": pr2, "dependabot_kind": "major"},
        )
        self.assertIn("queued for daily digest", out2)
        self.assertEqual(labeled[-1], (["needs-human"], ["agent:needs-fix"]))
        self.assertEqual(st.get("urgency"), "daily_digest")
        self.assertEqual(st.get("digest_reason"), "dev_major_failed_twice")


class GovernanceBatchSummaryTests(unittest.TestCase):
    def test_combines_governance_prs_into_one_summary_message_with_per_item_approve_links(self) -> None:
        items = [
            {
                "repo": "CodeGovernanceLab/AgentOps",
                "number": 107,
                "title": "fix(autoland): skip advisory wait on owner-approved",
                "head_sha": "e4467b1" + "0" * 33,
                "tier": "RED",
            },
            {
                "repo": "CodeGovernanceLab/PrGovernance",
                "number": 117,
                "title": "feat(train): weekly batched release train",
                "head_sha": "c82a978" + "0" * 33,
                "tier": "RED",
            },
            {
                "repo": "CodeGovernanceLab/CloudDeployKit",
                "number": 14,
                "title": "feat(verify): live read-only UI audit",
                "head_sha": "7406936" + "0" * 33,
                "tier": "RED",
            },
        ]
        msgs = build_governance_batch_messages(
            items,
            batch_title="Governance Upgrade Batch",
            sign_approve_callback=lambda repo, n, sha: f"ok:{repo}:{n}:{sha[:7]}",
        )
        self.assertEqual(len(msgs), 1)
        text = msgs[0]["text"]
        self.assertIn("3 PR(s)", text)
        self.assertIn("https://github.com/CodeGovernanceLab/AgentOps/pull/107", text)
        self.assertIn("https://github.com/CodeGovernanceLab/PrGovernance/pull/117", text)
        self.assertIn("https://github.com/CodeGovernanceLab/CloudDeployKit/pull/14", text)
        kb = msgs[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(kb), 3)
        self.assertEqual(kb[0][0]["callback_data"], "ok:CodeGovernanceLab/AgentOps:107:e4467b1")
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
