import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ext_mod = _load("agentops_external_review", ROOT / "bin/agentops-external-review")
al_mod = _load("agentops_autoland_ext_test", ROOT / "bin/agentops-autoland")

HEAD = "a" * 40


class FakeGitHub:
    def __init__(self, pr, files=None, comments=None):
        self.pr = pr
        self.files = files or []
        self.comments = comments or []
        self.writes = []

    def get(self, path):
        if "/pulls/" in path and not path.endswith("/files"):
            return self.pr
        return None

    def pages(self, path, key=None):
        if path.endswith("/comments"):
            return list(self.comments)
        if path.endswith("/files"):
            return list(self.files)
        return []

    def call(self, method, path, body=None, accept="application/vnd.github+json"):
        self.writes.append((method, path, body))
        return 201, {"id": 1}


class ExternalReviewTests(unittest.TestCase):
    def _cfg(self):
        return {
            "AGENTOPS_OWNERS": "acme",
            "AGENTOPS_BUILDER_LOGIN": "agentops-builder[bot]",
            "AGENTOPS_COORDINATOR_LOGIN": "agentops-coordinator",
            "AGENTOPS_AUTHORS": "agentops-builder[bot] owner-user dependabot[bot]",
            "AI_GATEWAY_URL": "https://gateway.example",
            "AI_GATEWAY_TOKEN": "synthetic-oidc-token",
        }

    def _pr(self, *, login="outside-dev", sha=HEAD, draft=False, state="open"):
        return {
            "number": 12,
            "state": state,
            "draft": draft,
            "user": {"login": login, "type": "User"},
            "head": {"sha": sha, "repo": {"full_name": "outside-dev/app"}},
            "base": {"ref": "main", "repo": {"full_name": "acme/app"}},
        }

    def test_skips_internal_authors_and_drafts(self):
        for pr in (
            self._pr(login="agentops-builder[bot]"),
            self._pr(login="owner-user"),
            self._pr(draft=True),
            self._pr(state="closed"),
        ):
            gh = FakeGitHub(pr, files=[{"filename": "src/a.py", "patch": "+x = 1"}])
            rev = ext_mod.ExternalReviewer(self._cfg(), token_fn=lambda *_: "t", client=lambda *_: gh)
            outcome, _ = rev.review_pr("acme/app", 12)
            self.assertEqual(outcome, "skipped")
            self.assertEqual(gh.writes, [])

    def test_posts_single_advisory_comment_and_dedupes_head(self):
        gh = FakeGitHub(
            self._pr(),
            files=[{"filename": "src/a.py", "status": "modified", "additions": 2, "deletions": 0, "patch": "+print(1)"}],
        )

        def fake_review(ep, sys_prompt, user_prompt):
            raw = json.dumps({
                "verdict": "approve",
                "max_severity": "NONE",
                "should_be_red": False,
                "summary": "Clean small change.",
                "findings": [],
            })
            return raw, {"x-gateway-vendor": "google", "x-gateway-model": "gemini-3.6-flash"}

        rev = ext_mod.ExternalReviewer(
            self._cfg(),
            token_fn=lambda *_: "t",
            client=lambda *_: gh,
            review_fn=fake_review,
        )
        outcome, _ = rev.review_pr("acme/app", 12)
        self.assertEqual(outcome, "acted")
        self.assertEqual(len(gh.writes), 1)
        method, path, body = gh.writes[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/repos/acme/app/issues/12/comments")
        self.assertIn(ext_mod.review_marker(HEAD), body["body"])
        self.assertIn("Advisory only", body["body"])

        # Re-running for the same head skips without posting again.
        gh.comments.append({"user": {"login": "agentops-coordinator[bot]", "type": "Bot"}, "body": body["body"]})
        outcome2, msg2 = rev.review_pr("acme/app", 12)
        self.assertEqual(outcome2, "skipped")
        self.assertIn("already reviewed", msg2)
        self.assertEqual(len(gh.writes), 1)

    def test_enforces_max_heads_per_pr_cap(self):
        prior = [
            {
                "user": {"login": "agentops-coordinator[bot]", "type": "Bot"},
                "body": ext_mod.review_marker(ch * 40),
            }
            for ch in ("1", "2", "3")
        ]
        gh = FakeGitHub(self._pr(sha="4" * 40), files=[{"filename": "a.py", "patch": "+1"}], comments=prior)
        rev = ext_mod.ExternalReviewer(self._cfg(), token_fn=lambda *_: "t", client=lambda *_: gh)
        outcome, msg = rev.review_pr("acme/app", 12)
        self.assertEqual(outcome, "skipped")
        self.assertIn("head cap reached", msg)
        self.assertEqual(gh.writes, [])

    def test_autoland_policy_accepts_block_severe_ai_review_mode(self):
        coord = al_mod.Coordinator({"AGENTOPS_OWNERS": "acme", "AGENTOPS_OWNER_LOGIN": "owner-user"})

        class PolicyGh:
            def get(self, path):
                if ".github/governance/policy.json" in path:
                    import base64
                    raw = json.dumps({"ai_review": "block-severe", "max_evidence_age_hours": 168}).encode()
                    return {"content": base64.b64encode(raw).decode()}
                return None

        pol = coord.policy(PolicyGh(), "acme/app", "main")
        self.assertEqual(pol["ai_review"], "block-severe")

    def test_discards_review_when_head_changes_during_evaluation(self):
        gh = FakeGitHub(self._pr(sha=HEAD), files=[{"filename": "a.py", "patch": "+1"}])

        def mutate_head(ep, sys_prompt, user_prompt):
            gh.pr["head"]["sha"] = "b" * 40
            raw = json.dumps({
                "verdict": "approve",
                "max_severity": "NONE",
                "should_be_red": False,
                "summary": "ok",
                "findings": [],
            })
            return raw, {"x-gateway-vendor": "google", "x-gateway-model": "gemini-3.6-flash"}

        rev = ext_mod.ExternalReviewer(self._cfg(), token_fn=lambda *_: "t", client=lambda *_: gh, review_fn=mutate_head)
        outcome, msg = rev.review_pr("acme/app", 12)
        self.assertEqual(outcome, "skipped")
        self.assertIn("head changed", msg)
        self.assertEqual(gh.writes, [])

    def test_skips_posting_when_gateway_returns_skipped_state(self):
        gh = FakeGitHub(self._pr(sha=HEAD), files=[{"filename": "a.py", "patch": "+1"}])

        def gateway_timeout(ep, sys_prompt, user_prompt):
            raise TimeoutError("gateway timeout")

        rev = ext_mod.ExternalReviewer(self._cfg(), token_fn=lambda *_: "t", client=lambda *_: gh, review_fn=gateway_timeout)
        outcome, msg = rev.review_pr("acme/app", 12)
        self.assertEqual(outcome, "skipped")
        self.assertIn("unavailable", msg)
        self.assertEqual(gh.writes, [])


if __name__ == "__main__":
    unittest.main()
