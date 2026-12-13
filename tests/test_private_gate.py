import base64
import hashlib
import unittest

from gates.private_gate import load_private_gate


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
            repo="PigbibiGovOps/TravelComplianceWatch",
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


if __name__ == "__main__":
    unittest.main()
