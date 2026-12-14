"""Unit and end-to-end tests for deterministic trusted PrGovernance pin-bump auto-merge."""
from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gates.trusted_pin_bump import (  # noqa: E402
    PRG_REPO,
    analyze_pure_prg_pin_bump,
    verify_prgovernance_sha_provenance,
)

loader = importlib.machinery.SourceFileLoader("agentops_autoland_pin_test", str(ROOT / "bin" / "agentops-autoland"))
spec = importlib.util.spec_from_loader(loader.name, loader)
al = importlib.util.module_from_spec(spec)
loader.exec_module(al)

REPO = "acme/app"
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
OLD_PRG = "1" * 40
NEW_PRG = "2" * 40


def b64(text: str) -> dict:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "encoding": "base64"}


def make_file(filename: str, patch: str, status: str = "modified") -> dict:
    adds = sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++ "))
    dels = sum(1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("--- "))
    return {"filename": filename, "status": status, "additions": adds, "deletions": dels, "patch": patch}


class FakeGitHub:
    def __init__(self, routes: dict):
        self.routes = dict(routes)
        self.writes: list[tuple] = []

    def get(self, path: str):
        if path in self.routes:
            v = self.routes[path]
            if isinstance(v, Exception):
                raise v
            return v
        base = path.split("?")[0]
        if base in self.routes:
            v = self.routes[base]
            if isinstance(v, Exception):
                raise v
            return v
        return None

    def pages(self, path: str, key=None):
        v = self.get(path)
        if v is None:
            return []
        if key and isinstance(v, dict):
            return list(v.get(key) or [])
        return list(v) if isinstance(v, list) else []

    def call(self, method: str, path: str, body=None, accept=None):
        clean = path.split("?")[0]
        self.writes.append((method, clean, body))
        if method == "PUT" and clean.endswith("/merge"):
            return 200, {"sha": "c" * 40}
        return 200, {"id": 900}


class TrustedPrGovernancePinBumpTests(unittest.TestCase):
    WF_HEAD = (
        "name: Risk Gate\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  gate:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - uses: {PRG_REPO}/pr-governance@{NEW_PRG}\n"
    )
    WF_PATCH = (
        "@@ -8,1 +8,1 @@\n"
        f"-      - uses: {PRG_REPO}/pr-governance@{OLD_PRG}\n"
        f"+      - uses: {PRG_REPO}/pr-governance@{NEW_PRG}\n"
    )
    CFG_PATCH = (
        "@@ -2,1 +2,1 @@\n"
        f'-  "prgovernance_sha": "{OLD_PRG}",\n'
        f'+  "prgovernance_sha": "{NEW_PRG}",\n'
    )

    def _provenance_routes(self, *, on_main: bool = True, owner_approved: bool = True, release_tag: bool = False) -> dict:
        r = {
            f"/repos/{PRG_REPO}": {"default_branch": "main"},
            f"/repos/{PRG_REPO}/compare/{NEW_PRG}...main": {"status": "identical" if on_main else "diverged"},
            f"/repos/{PRG_REPO}/commits/{NEW_PRG}/pulls": [
                {
                    "number": 116,
                    "merged_at": "2026-12-14T17:20:00Z",
                    "base": {"ref": "main"},
                    "labels": [{"name": "owner-approved"}] if owner_approved else [],
                }
            ] if (on_main and not release_tag) else [],
            f"/repos/{PRG_REPO}/issues/116/timeline": [
                {"event": "labeled", "label": {"name": "owner-approved"}, "actor": {"login": "boss", "type": "User"}},
            ] if owner_approved else [],
            f"/repos/{PRG_REPO}/tags": [{"name": "v3.8.0", "commit": {"sha": NEW_PRG}}] if release_tag else [],
            f"/repos/{PRG_REPO}/releases/tags/v3.8.0": {
                "draft": False,
                "author": {"login": "boss", "type": "User"},
            } if release_tag else None,
        }
        return r

    def _base_e2e_routes(self, pr_files: list[dict], *, extra: dict | None = None) -> dict:
        r = {
            f"/repos/{REPO}/pulls/1": {
                "state": "open",
                "draft": False,
                "changed_files": len(pr_files),
                "additions": sum(f["additions"] for f in pr_files),
                "deletions": sum(f["deletions"] for f in pr_files),
                "user": {"login": "cgl-agent-builder[bot]", "type": "Bot"},
                "labels": [],
                "base": {"ref": "main", "sha": BASE_SHA, "repo": {"default_branch": "main"}},
                "mergeable_state": "clean",
                "head": {"sha": HEAD_SHA, "ref": "chore/pin-prgovernance", "repo": {"full_name": REPO}},
            },
            f"/repos/{REPO}/pulls/1/files": pr_files,
            f"/repos/{REPO}/commits/{HEAD_SHA}/check-runs": {
                "check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]
            },
            f"/repos/{REPO}/commits/{HEAD_SHA}/statuses": [
                {"context": "risk-gate", "state": "success", "description": "R2: cleared", "creator": {"login": "github-actions[bot]"}}
            ],
            f"/repos/{REPO}/issues/1/comments": [],
            f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml?ref={HEAD_SHA}": b64(self.WF_HEAD),
        }
        r.update(extra or {})
        return r

    def test_pure_pin_bump_workflow_and_gov_config_auto_merges_green_no_ai_no_card(self):
        pr_files = [
            make_file(".github/workflows/risk-gate.yml", self.WF_PATCH),
            make_file(".github/governance/pins.json", self.CFG_PATCH),
        ]
        routes = self._base_e2e_routes(pr_files, extra=self._provenance_routes(on_main=True, owner_approved=True))
        fake = FakeGitHub(routes)
        review_calls = []
        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_OWNER_LOGIN": "boss",
                "AGENTOPS_REVIEWER_LOGINS": "chatgpt-codex-connector[bot]",
            },
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
            yellow_review_fn=lambda *a: review_calls.append(a),
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("merged", res)
        self.assertIn("(GREEN)", res)
        self.assertEqual(review_calls, [], "must not invoke AI review on deterministic pin bump")
        cards = [w[2]["body"] for w in fake.writes if w[0] == "POST" and w[1].endswith("/comments") and "Owner Decision Card" in w[2]["body"]]
        self.assertEqual(cards, [], "must not post Owner card on deterministic pin bump")

    def test_pure_pin_bump_verified_by_owner_release_tag_passes(self):
        fake = FakeGitHub(self._provenance_routes(on_main=True, owner_approved=False, release_tag=True))
        ok, why = verify_prgovernance_sha_provenance(fake, [NEW_PRG], owner_login="boss")
        self.assertTrue(ok, why)

    def test_pin_bump_plus_any_extra_change_falls_back_to_normal_tiering_red(self):
        # Extra comment change on the uses line OR extra file -> rejected from deterministic fast path.
        extra_comment_patch = (
            "@@ -8,1 +8,1 @@\n"
            f"-      - uses: {PRG_REPO}/pr-governance@{OLD_PRG}\n"
            f"+      - uses: {PRG_REPO}/pr-governance@{NEW_PRG} # extra\n"
        )
        ok_comment, _, _ = analyze_pure_prg_pin_bump(
            pr={"changed_files": 1},
            pr_files=[make_file(".github/workflows/risk-gate.yml", extra_comment_patch)],
            head_contents={".github/workflows/risk-gate.yml": self.WF_HEAD},
        )
        self.assertFalse(ok_comment)

        # Pin bump + extra unrelated line in workflow -> normal tiering -> RED card.
        extra_line_patch = (
            "@@ -7,2 +7,3 @@\n"
            "     steps:\n"
            f"-      - uses: {PRG_REPO}/pr-governance@{OLD_PRG}\n"
            f"+      - uses: {PRG_REPO}/pr-governance@{NEW_PRG}\n"
            "+      - run: echo sneaky\n"
        )
        pr_files = [make_file(".github/workflows/risk-gate.yml", extra_line_patch)]
        wf_with_extra = self.WF_HEAD + "      - run: echo sneaky\n"
        routes = self._base_e2e_routes(
            pr_files,
            extra={
                **self._provenance_routes(on_main=True, owner_approved=True),
                f"/repos/{REPO}/contents/.github/workflows/risk-gate.yml?ref={HEAD_SHA}": b64(wf_with_extra),
            },
        )
        fake = FakeGitHub(routes)
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss"},
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

    def test_sha_not_on_main_fails_closed_to_red(self):
        pr_files = [make_file(".github/workflows/risk-gate.yml", self.WF_PATCH)]
        routes = self._base_e2e_routes(pr_files, extra=self._provenance_routes(on_main=False, owner_approved=True))
        fake = FakeGitHub(routes)
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss"},
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        self.assertIn("not on CodeGovernanceLab/PrGovernance main", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

    def test_unapproved_sha_on_main_fails_closed_to_red(self):
        pr_files = [make_file(".github/workflows/risk-gate.yml", self.WF_PATCH)]
        routes = self._base_e2e_routes(pr_files, extra=self._provenance_routes(on_main=True, owner_approved=False, release_tag=False))
        fake = FakeGitHub(routes)
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss"},
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        self.assertIn("lacks verified owner-approved", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))

    def test_explicit_owner_path_protection_blocks_pin_bump_fast_path(self):
        pr_files = [make_file(".github/workflows/risk-gate.yml", self.WF_PATCH)]
        pol_with_owner = json.dumps({
            "version": "pr-governance/v3",
            "mode": "enforce",
            "r0_paths": [],
            "r2_paths": [],
            "autoland": {"owner_paths": [".github/workflows/risk-gate.yml"]},
        })
        routes = self._base_e2e_routes(
            pr_files,
            extra={
                **self._provenance_routes(on_main=True, owner_approved=True),
                f"/repos/{REPO}/contents/.github/governance/policy.json?ref=main": b64(pol_with_owner),
            },
        )
        fake = FakeGitHub(routes)
        coord = al.Coordinator(
            {"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "boss"},
            token_fn=lambda *_: "t",
            client=lambda _: fake,
            out=lambda *_: None,
        )
        res = coord.evaluate(REPO, 1)
        self.assertIn("needs human (RED)", res)
        self.assertIn("owner paths", res)
        self.assertFalse(any(w[0] == "PUT" and w[1].endswith("/merge") for w in fake.writes))


if __name__ == "__main__":
    unittest.main()
