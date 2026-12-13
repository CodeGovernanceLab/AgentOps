import base64
import hashlib
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

from gates.private_gate import load_private_gate

ROOT = Path(__file__).resolve().parent.parent


def _load_autoland():
    loader = importlib.machinery.SourceFileLoader("autoland_gate_wiring", str(ROOT / "bin/agentops-autoland"))
    spec = importlib.util.spec_from_loader("autoland_gate_wiring", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeGitHub:
    def __init__(self, payloads: dict[str, dict | None]):
        self.payloads = payloads

    def get(self, path: str):
        return self.payloads.get(path)


def _b64(raw: bytes) -> dict[str, str]:
    return {"content": base64.b64encode(raw).decode("ascii")}


class PrivateGateLoaderTests(unittest.TestCase):
    def test_vendored_allowlisted_gate_is_used_when_present(self):
        script = b"# vendored gate\n"
        digest = hashlib.sha256(script).hexdigest()
        gh = _FakeGitHub({"/repos/org/priv/contents/governance/merge_gate.py": _b64(script)})
        code, err = load_private_gate(gh=gh, repo="org/priv", gate_hashes={digest})
        self.assertEqual((code, err), (script, ""))

    def test_vendored_unlisted_gate_fails_closed(self):
        gh = _FakeGitHub({"/repos/org/priv/contents/governance/merge_gate.py": _b64(b"tampered")})
        code, err = load_private_gate(gh=gh, repo="org/priv", gate_hashes={"0" * 64})
        self.assertIsNone(code)
        self.assertIn("allowlist", err)

    def test_canonical_gate_fallback_succeeds_when_vendored_missing(self):
        script = b"# canonical PrGovernance gate\n"
        digest = hashlib.sha256(script).hexdigest()
        canonical = {
            "repo": "CodeGovernanceLab/PrGovernance",
            "path": "local/merge_gate.py",
            "ref": "a" * 40,
            "sha256": digest,
        }
        gh_priv = _FakeGitHub({})
        gh_cgl = _FakeGitHub({f"/repos/CodeGovernanceLab/PrGovernance/contents/local/merge_gate.py?ref={'a' * 40}": _b64(script)})
        code, err = load_private_gate(
            gh=gh_priv,
            repo="org/private-repo",
            gate_hashes={digest},
            canonical_gate=canonical,
            api_for_owner=lambda owner: gh_cgl if owner == "CodeGovernanceLab" else None,
        )
        self.assertEqual((code, err), (script, ""))

    def test_canonical_gate_sha_mismatch_fails_closed(self):
        expected = hashlib.sha256(b"expected").hexdigest()
        canonical = {
            "repo": "CodeGovernanceLab/PrGovernance",
            "path": "local/merge_gate.py",
            "ref": "b" * 40,
            "sha256": expected,
        }
        gh = _FakeGitHub({f"/repos/CodeGovernanceLab/PrGovernance/contents/local/merge_gate.py?ref={'b' * 40}": _b64(b"different")})
        code, err = load_private_gate(
            gh=gh,
            repo="org/priv",
            gate_hashes={expected},
            canonical_gate=canonical,
        )
        self.assertIsNone(code)
        self.assertIn("sha256 mismatch", err)

    def test_missing_canonical_config_returns_private_gate_missing(self):
        code, err = load_private_gate(gh=_FakeGitHub({}), repo="org/priv", gate_hashes=set())
        self.assertEqual((code, err), (None, "private gate missing"))


class AutolandCanonicalGateWiringTests(unittest.TestCase):
    def test_coordinator_gate_merge_uses_canonical_gate_when_vendored_missing(self):
        al = _load_autoland()
        script = b'import json; print(json.dumps({"verdict": "pass", "reasons": []}))\n'
        digest = hashlib.sha256(script).hexdigest()
        canonical_path = f"/repos/CodeGovernanceLab/PrGovernance/contents/local/merge_gate.py?ref={'a' * 40}"

        class _Client(_FakeGitHub):
            token = "tok"

        gh_priv = _Client({})
        gh_cgl = _Client({canonical_path: _b64(script)})

        coord = al.Coordinator(cfg={"AGENTOPS_OWNERS": "org CodeGovernanceLab"}, dry=True, out=lambda _: None)
        self.assertIsInstance(coord.canonical_gate, dict)
        coord.gate_hashes = {digest}
        coord.canonical_gate = {
            "repo": "CodeGovernanceLab/PrGovernance",
            "path": "local/merge_gate.py",
            "ref": "a" * 40,
            "sha256": digest,
        }
        coord.gh["coordinator:codegovernancelab"] = gh_cgl

        result = coord.gate_merge(
            gh_priv,
            "org/private-repo",
            42,
            {"number": 42},
            set(),
            None,
            {},
            {},
        )
        self.assertEqual(result, "would merge through gate")

    def test_coordinator_wires_dependabot_rebase_rejection_guard(self):
        al = _load_autoland()
        coord = al.Coordinator(cfg={"AGENTOPS_OWNERS": "org"}, dry=True, out=lambda _: None)
        escalated: list[str] = []
        coord.escalate = lambda gh, repo, n, labels, cid, st, reason, context=None: (
            escalated.append(reason) or f"escalated: {reason}"
        )
        comments = [
            {
                "user": {"login": "dependabot[bot]"},
                "created_at": "2026-12-13T10:05:00Z",
                "body": "Sorry, I can't rebase this PR because someone else edited it.",
            }
        ]
        st = {
            "dependabot_rebase_head": "a" * 40,
            "dependabot_rebase_at": "2026-12-13T10:00:00Z",
        }
        result = coord._handle_dependabot_rebase(
            _FakeGitHub({}),
            "org/repo",
            7,
            {"number": 7},
            set(),
            None,
            st,
            {},
            [],
            {},
            comments,
            "a" * 40,
            False,
        )
        self.assertTrue(result.startswith("escalated:"))
        self.assertEqual(len(escalated), 1)


if __name__ == "__main__":
    unittest.main()
