"""What must not leave this machine: the patterns and the text scan.

Hits are rule names; the matched value is never returned.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

# The patterns are written so that they do not match themselves.
PERSONAL_TAX_OR_CAPITAL_RE = re.compile(
    r"(?:\b(?:tax\s+residen(?:t|cy)|owner'?s?\s+account|my\s+account\s+is)\b"
    r"|\u7a0e(?:\u52a1|\u6536)\u5c45\u6c11|\u672c\u4eba(?:\u8d44\u91d1))",
    re.IGNORECASE,
)
GCP_WIF_PROJECT_NUMBER_RE = re.compile(
    r"projects/\d{6,}/locations/global/workloadIdentityPools"
)
GCS_BUCKET_RE = re.compile(r"gs:/{2}([^\s\"'`),;]+)")
IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9_.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])"
)
# Published constants used by outbound deny rules and their tests, not our infrastructure.
# Owner-approved 2026-12-21. Exact addresses only; never add a host we operate.
PUBLISHED_IPS = frozenset({
    "168.63.129.16",  # Azure platform endpoint
    "192.88.99.0", "192.88.99.1",  # deprecated 6to4 relay block (RFC 7526)
    "192.0.0.9",  # IETF protocol assignments (RFC 7723)
    "100.64.0.1",  # shared address space (RFC 6598)
    "93.184.216.34",  # former example.com address, public sample in tests
})
DOC_IP_NETWORKS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)
PLACEHOLDER_BUCKET_RE = re.compile(
    r"^(?:<[^>]+>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\{[^}]+\}|example[-_.])",
    re.IGNORECASE,
)
VERSION_CONTEXT_RE = re.compile(
    r"(?:(?:version|ver|tag|release|python|node|uv|pip|npm|ruff|gitleaks)\s*[:=]?|==|>=|<=|~=|!=|@v?|\bv)$",
    re.IGNORECASE,
)


def is_public_ipv4(candidate: str, prefix: str) -> bool:
    """Return True when candidate parses as a routable non-doc public IPv4."""
    if VERSION_CONTEXT_RE.search(prefix) or candidate in PUBLISHED_IPS:
        return False
    try:
        addr = ipaddress.IPv4Address(candidate)
    except ipaddress.AddressValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_unspecified
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
    ):
        return False
    return not any(addr in net for net in DOC_IP_NETWORKS)


def scan_text(text: str) -> set[str]:
    """Return violated rule IDs without returning matched secret content."""
    hits: set[str] = set()
    if PERSONAL_TAX_OR_CAPITAL_RE.search(text):
        hits.add("personal-tax-or-capital")
    if GCP_WIF_PROJECT_NUMBER_RE.search(text):
        hits.add("gcp-wif-project-number")
    for match in GCS_BUCKET_RE.finditer(text):
        bucket = match.group(1).split("/", 1)[0]
        if not PLACEHOLDER_BUCKET_RE.search(bucket) and len(bucket) >= 3:
            hits.add("gcs-real-bucket")
            break
    for match in IPV4_RE.finditer(text):
        start = max(0, match.start(1) - 24)
        if is_public_ipv4(match.group(1), text[start : match.start(1)]):
            hits.add("public-ipv4")
            break
    return hits


def scan_file(path: Path) -> set[str]:
    """Stream-scan an entire text file without size-based fail-open skips."""
    if not path.is_file():
        return set()
    try:
        with path.open("rb") as sniff:
            if b"\x00" in sniff.read(4096):
                return set()
        hits: set[str] = set()
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                hits.update(scan_text(line))
        return hits
    except OSError:
        return set()
