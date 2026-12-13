"""Load and SHA-256 verify the merge gate script for private repositories.

Supports both legacy per-repository vendored ``governance/merge_gate.py`` and
a single canonical pinned copy in ``CodeGovernanceLab/PrGovernance`` declared
under ``gates/allowlist.json["canonical_gate"]``, eliminating per-repo copies
and version drift.
"""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from typing import Any


def _parse_canonical_spec(canonical_gate: dict[str, Any] | None) -> tuple[str, str, str, str] | None:
    if not isinstance(canonical_gate, dict):
        return None
    repo = str(canonical_gate.get("repo") or "").strip()
    path = str(canonical_gate.get("path") or "").strip().lstrip("/")
    ref = str(canonical_gate.get("ref") or "").strip()
    sha = str(canonical_gate.get("sha256") or "").strip().lower()
    if not (repo and "/" in repo and path and ref and sha):
        return None
    return repo, path, ref, sha


def _decode_verified(
    data: dict[str, Any],
    *,
    gate_hashes: set[str],
    expected_sha: str | None = None,
    mismatch_reason: str,
) -> tuple[bytes | None, str]:
    code = base64.b64decode(data["content"])
    digest = hashlib.sha256(code).hexdigest()
    if digest not in gate_hashes or (expected_sha is not None and digest != expected_sha):
        return None, mismatch_reason
    return code, ""


def load_private_gate(
    *,
    gh: Any,
    repo: str,
    gate_hashes: set[str],
    canonical_gate: dict[str, Any] | None = None,
    api_for_owner: Callable[[str], Any] | None = None,
) -> tuple[bytes | None, str]:
    """Return ``(gate_bytes, "")`` on verified match, or ``(None, reason)``."""
    data = gh.get(f"/repos/{repo}/contents/governance/merge_gate.py")
    if data and "content" in data:
        return _decode_verified(
            data,
            gate_hashes=gate_hashes,
            mismatch_reason="merge gate version is not on the reviewed allowlist",
        )

    spec = _parse_canonical_spec(canonical_gate)
    if spec is None:
        return None, "private gate missing"
    cg_repo, cg_path, cg_ref, cg_sha = spec
    if cg_sha not in gate_hashes:
        return None, "canonical merge gate hash is not on the reviewed allowlist"

    client = (api_for_owner(cg_repo.split("/")[0]) if api_for_owner else None) or gh
    cg_data = client.get(f"/repos/{cg_repo}/contents/{cg_path}?ref={cg_ref}")
    if not cg_data or "content" not in cg_data:
        return None, f"canonical merge gate unavailable ({cg_repo}@{cg_ref[:8]})"
    return _decode_verified(
        cg_data,
        gate_hashes=gate_hashes,
        expected_sha=cg_sha,
        mismatch_reason="canonical merge gate sha256 mismatch",
    )
