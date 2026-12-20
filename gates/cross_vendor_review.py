"""Cross-vendor AI review quorum for YELLOW tier pull requests.

Rules:
  - Vendor A = GitHub Codex connector review on the same head commit SHA (vendor `openai`).
  - Vendor B = first available distinct-vendor reviewer from existing AI configuration
    in strict priority order (no new provider variables or copied secrets):
      0. Central gateway `review` (vendor verified from the response)
      1. OpenCode `review_cross` (`OPENCODE_CROSS_REVIEW_MODEL` via OpenCode Go)
      2. OpenCode `review_primary` (`OPENCODE_REVIEW_MODEL` via OpenCode Go)
      3. Anthropic or Gemini through the existing QuantAIService `api-tier-models.json`
         roster and budget admission
      4. `AGENTOPS_BRIEF_*`
  - Runtime vendor verification: derive vendor from the resolved model id on every run
    (model rotation can change a role's vendor). Two distinct known vendors are required;
    otherwise escalate immediately to a single YELLOW card and never auto-approve on one.
  - Never loop: at most one review per vendor per head SHA; daily YELLOW cap and monthly
    budget ceiling escalate to a card immediately with no queueing or retries.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
GEMINI_MODELS_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

COMPLETE_COVERAGE = frozenset({"complete", "completed", "full", "reported_complete", "all"})
SEVERITY = {
    "P0": 0, "CRITICAL": 0,
    "P1": 1, "HIGH": 1,
    "P2": 2, "MEDIUM": 2,
    "P3": 3, "LOW": 3,
}
SEVERITY_CANON = {0: "CRITICAL", 1: "HIGH", 2: "MEDIUM", 3: "LOW"}
CLEAN_SEVERITY_LABELS = frozenset({"", "NONE", "CLEAN", "INFO", "N/A"})

# Mirrors QuantAIService/config/api-tier-models.json (schema_version: api.tier-models.v1)
# so AgentOps can apply the exact same tier roster and rate_caps budget admission when
# Anthropic or Gemini keys are already present in the environment.
DEFAULT_API_TIER_MODELS = {
    "schema_version": "api.tier-models.v1",
    "tier_models": {
        "anthropic": {
            "simple": ["claude-haiku-4-5"],
            "standard": ["claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"],
            "complex": ["claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-sonnet-4-6"],
        },
        "gemini": {
            "simple": ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite"],
            "standard": ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
            "complex": ["gemini-4-neon", "gemini-4-hydrogen"],
        },
    },
    "rate_caps": {
        "anthropic": {"simple": [2.0, 10.0], "standard": [4.0, 20.0], "complex": [16.0, 80.0]},
        "gemini": {"simple": [0.35, 2.5], "standard": [1.5, 7.5], "complex": [3.5, 20.0]},
        "opencode_go": {"standard": [1.0, 4.0]},
        "deepseek": {"standard": [0.5, 2.0]},
        "default": {"standard": [4.0, 20.0]},
    },
}

_HARNESS_PREFIX_RE = re.compile(
    r"^(?:opencode-go/|opencode/|openrouter/|models/)+",
    re.I,
)

_VENDOR_ALIASES = {
    "openai": "openai",
    "chatgpt": "openai",
    "codex": "openai",
    "deepseek": "deepseek",
    "google": "google",
    "gemini": "google",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "zhipu": "zhipu",
    "zhipuai": "zhipu",
    "bigmodel": "zhipu",
    "glm": "zhipu",
    "moonshot": "moonshot",
    "moonshotai": "moonshot",
    "kimi": "moonshot",
    "minimax": "minimax",
    "xai": "xai",
    "grok": "xai",
    "alibaba": "alibaba",
    "qwen": "alibaba",
    "meta": "meta",
    "llama": "meta",
    "mistral": "mistral",
}

_MODEL_VENDOR_PATTERNS = (
    (re.compile(r"(?:^|[/:-])(?:gpt(?:[._-]|$)|o[134](?:[._-]|$)|codex|chatgpt)", re.I), "openai"),
    (re.compile(r"(?:^|[/:-])claude(?:[._-]|$)", re.I), "anthropic"),
    (re.compile(r"(?:^|[/:-])gemini(?:[._-]|$)", re.I), "google"),
    (re.compile(r"deepseek", re.I), "deepseek"),
    (re.compile(r"(?:^|[/:-])(?:chat)?glm(?:[._0-9-]|$)", re.I), "zhipu"),
    (re.compile(r"(?:^|[/:-])(?:kimi|moonshot)(?:[._0-9-]|$)", re.I), "moonshot"),
    (re.compile(r"(?:^|[/:-])minimax(?:[._0-9-]|$)", re.I), "minimax"),
    (re.compile(r"(?:^|[/:-])grok(?:[._0-9-]|$)", re.I), "xai"),
    (re.compile(r"(?:^|[/:-])qwen(?:[._0-9-]|$)", re.I), "alibaba"),
    (re.compile(r"(?:^|[/:-])llama(?:[._0-9-]|$)", re.I), "meta"),
    (re.compile(r"(?:^|[/:-])(?:mistral|mixtral|codestral)", re.I), "mistral"),
)

_HOST_VENDOR_PATTERNS = (
    (re.compile(r"(?:^|\.)openai\.com$", re.I), "openai"),
    (re.compile(r"(?:^|\.)deepseek\.com$", re.I), "deepseek"),
    (re.compile(r"(?:^|\.)googleapis\.com$", re.I), "google"),
    (re.compile(r"(?:^|\.)anthropic\.com$", re.I), "anthropic"),
    (re.compile(r"(?:^|\.)bigmodel\.cn$", re.I), "zhipu"),
    (re.compile(r"(?:^|\.)moonshot\.(?:cn|ai)$", re.I), "moonshot"),
    (re.compile(r"(?:^|\.)x\.ai$", re.I), "xai"),
    (re.compile(r"(?:^|\.)mistral\.ai$", re.I), "mistral"),
)

_LOGIN_VENDOR_PATTERNS = (
    (re.compile(r"codex|chatgpt|openai", re.I), "openai"),
    (re.compile(r"deepseek", re.I), "deepseek"),
    (re.compile(r"gemini|google", re.I), "google"),
    (re.compile(r"claude|anthropic", re.I), "anthropic"),
    (re.compile(r"grok|xai", re.I), "xai"),
)


def _norm_login_key(login: str) -> str:
    s = str(login or "").strip().lower()
    if s.startswith("app/"):
        s = s[4:]
    return s[:-5] if s.endswith("[bot]") else s


def canonical_vendor(raw: str) -> str:
    """Return canonical lowercase vendor name, or '' when unknown or a generic harness."""
    key = re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())
    if not key or key in ("unknown", "opencode", "opencodego", "openrouter", "none", "auto"):
        return ""
    return _VENDOR_ALIASES.get(key, key)


def strip_harness_prefix(model: str) -> str:
    """Strip routing/harness prefixes such as `opencode-go/` to get the underlying model id."""
    return _HARNESS_PREFIX_RE.sub("", str(model or "").strip())


def vendor_from_model_id(model: str) -> str:
    """Derive canonical vendor directly from a resolved model id at runtime, or '' if unknown."""
    raw = str(model or "").strip()
    if not raw:
        return ""
    stripped = strip_harness_prefix(raw)
    for candidate in (stripped, raw):
        for rx, vendor in _MODEL_VENDOR_PATTERNS:
            if rx.search(candidate):
                return vendor
    # Explicit provider/model prefix when provider itself is a real vendor (e.g. openai/..., anthropic/...)
    if "/" in stripped:
        prefix = canonical_vendor(stripped.split("/", 1)[0])
        if prefix:
            return prefix
    return ""


def parse_vendor_map(raw: str) -> dict[str, str]:
    """Parse AGENTOPS_REVIEWER_VENDORS (JSON object or comma/space-separated login=vendor pairs)."""
    text = str(raw or "").strip()
    if not text:
        return {}
    out: dict[str, str] = {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return {}
        if isinstance(obj, dict):
            for k, v in obj.items():
                lk = _norm_login_key(str(k))
                vk = canonical_vendor(str(v))
                if lk and vk:
                    out[lk] = vk
        return out
    for part in re.split(r"[\s,]+", text):
        if "=" not in part:
            continue
        login, vendor = part.split("=", 1)
        lk = _norm_login_key(login)
        vk = canonical_vendor(vendor)
        if lk and vk:
            out[lk] = vk
    return out


def resolve_vendor(
    *,
    login: str = "",
    provider: str = "",
    model: str = "",
    api_url: str = "",
    explicit_vendor: str = "",
    vendor_map: dict[str, str] | None = None,
) -> str:
    """Deterministically resolve the AI model vendor, prioritizing runtime model id.

    Model rotation can change a role's vendor, so a recognized `model` id always takes
    precedence over static labels, hosts, or role names.
    """
    by_model = vendor_from_model_id(model)
    if by_model:
        return by_model
    v = canonical_vendor(explicit_vendor)
    if v:
        return v
    if vendor_map and login:
        mapped = vendor_map.get(_norm_login_key(login))
        if mapped:
            return canonical_vendor(mapped)
    v = canonical_vendor(provider)
    if v:
        return v
    for rx, vendor in _LOGIN_VENDOR_PATTERNS:
        if login and rx.search(login):
            return vendor
    if api_url:
        host = (urllib.parse.urlparse(api_url).hostname or "").lower()
        for rx, vendor in _HOST_VENDOR_PATTERNS:
            if host and rx.search(host):
                return vendor
    return ""


def _opencode_chat_url(base_url: str) -> str:
    clean = str(base_url or DEFAULT_OPENCODE_GO_BASE_URL).strip().rstrip("/")
    if not clean:
        clean = DEFAULT_OPENCODE_GO_BASE_URL
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def load_api_tier_models(cfg: dict | None = None, *, env: dict | None = None) -> dict:
    """Load QuantAIService-format `api-tier-models.json` roster, falling back to built-in defaults."""
    cfg = cfg or {}
    env = env if env is not None else {}
    raw_json = str(cfg.get("AGENTOPS_API_TIER_MODELS_JSON") or env.get("AGENTOPS_API_TIER_MODELS_JSON") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and isinstance(parsed.get("tier_models"), dict):
                return parsed
        except ValueError:
            pass
    path_str = str(cfg.get("AGENTOPS_API_TIER_MODELS_PATH") or env.get("AGENTOPS_API_TIER_MODELS_PATH") or "").strip()
    if path_str:
        p = Path(path_str)
        if p.is_file():
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("tier_models"), dict):
                    return parsed
            except (OSError, ValueError):
                pass
    return DEFAULT_API_TIER_MODELS


def estimate_review_cost_usd(
    prompt_chars: int = 12000,
    max_output_tokens: int = 400,
    *,
    rate_cap: tuple[float, float] | list[float] | None = None,
) -> float:
    """Conservatively estimate one YELLOW review call's USD cost from rate_caps (USD / 1M tokens)."""
    in_rate, out_rate = (4.0, 20.0)
    if isinstance(rate_cap, (list, tuple)) and len(rate_cap) == 2:
        try:
            in_rate = max(0.0, float(rate_cap[0]))
            out_rate = max(0.0, float(rate_cap[1]))
        except (TypeError, ValueError):
            in_rate, out_rate = (4.0, 20.0)
    est_input_tokens = math.ceil(max(0, int(prompt_chars)) / 3.0) + 500
    est_output_tokens = max(1, int(max_output_tokens))
    usd = (est_input_tokens * in_rate + est_output_tokens * out_rate) / 1_000_000.0
    return round(max(usd, 0.0001), 6)


def _gateway_rate_cap(rate_caps: dict) -> tuple[float, float]:
    """The hop is unknown at admission. Cover the highest input and output rates independently."""
    rates = [0.0, 0.0]
    for caps in (DEFAULT_API_TIER_MODELS["rate_caps"], rate_caps):
        for tiers in caps.values():
            if not isinstance(tiers, dict):
                continue
            for pair in tiers.values():
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    for i, rate in enumerate(pair):
                        try:
                            rates[i] = max(rates[i], float(rate))
                        except (TypeError, ValueError):
                            continue
    return rates[0], rates[1]


def resolve_yellow_vendor_b_candidates(
    cfg: dict,
    *,
    env: dict | None = None,
    exclude_vendors: set[str] | frozenset[str] = frozenset({"openai"}),
    remaining_budget_usd: float | None = None,
    prompt_chars: int = 12000,
    api_tier_models: dict | None = None,
    allow_keyless: bool = False,
) -> tuple[list[dict], list[str], bool]:
    """Build ordered Vendor B candidates strictly from existing AI configuration.

    Priority order:
      0. Central gateway `review` when URL and token are both available
      1. OpenCode `review_cross` (`OPENCODE_CROSS_REVIEW_MODEL`)
      2. OpenCode `review_primary` (`OPENCODE_REVIEW_MODEL`)
      3. Anthropic or Gemini through existing QuantAIService roster + budget admission
      4. `AGENTOPS_BRIEF_*`

    Returns `(candidates, skipped_notes, budget_blocked)`.
    """
    env = env if env is not None else {}

    def _get(*keys: str) -> str:
        for k in keys:
            v = str(cfg.get(k) or env.get(k) or "").strip()
            if v:
                return v
        return ""

    excluded = {canonical_vendor(v) for v in (exclude_vendors or ()) if canonical_vendor(v)}
    roster = api_tier_models if isinstance(api_tier_models, dict) else load_api_tier_models(cfg, env=env)
    rate_caps = roster.get("rate_caps") if isinstance(roster.get("rate_caps"), dict) else {}
    tier_models = roster.get("tier_models") if isinstance(roster.get("tier_models"), dict) else {}

    candidates: list[dict] = []
    skipped: list[str] = []
    seen_vendors: set[str] = set()
    budget_blocked = False

    def _admit(slot, api_url, api_key, model, vendor, rate_cap, **extra):
        nonlocal budget_blocked
        est_cost = estimate_review_cost_usd(prompt_chars=prompt_chars, rate_cap=rate_cap)
        if remaining_budget_usd is not None and est_cost > float(remaining_budget_usd) + 1e-9:
            budget_blocked = True
            skipped.append(
                f"{slot}: monthly budget admission denied (est ${est_cost:.4f} > remaining ${max(0.0, float(remaining_budget_usd)):.4f})"
            )
            return
        if vendor:
            seen_vendors.add(vendor)
        candidates.append({
            "source_slot": slot,
            "api_url": api_url,
            "api_key": api_key,
            "model": model,
            "vendor": vendor,
            "estimated_cost_usd": est_cost,
            **extra,
        })

    def _consider(
        slot: str,
        *,
        api_url: str,
        api_key: str,
        model: str,
        rate_cap: tuple[float, float] | list[float],
        key_hint: str,
        allow_host_fallback: bool = False,
    ) -> None:
        if not model:
            return
        vendor = vendor_from_model_id(model)
        if not vendor and allow_host_fallback:
            vendor = resolve_vendor(model=model, api_url=api_url)
        if not vendor:
            skipped.append(f"{slot}: cannot verify vendor from model '{model}'")
            return
        if vendor in excluded:
            skipped.append(f"{slot}: resolved model '{model}' has same vendor '{vendor}' as Vendor A")
            return
        if vendor in seen_vendors:
            return
        if not api_url:
            skipped.append(f"{slot}: missing endpoint URL")
            return
        if not api_key and not allow_keyless:
            skipped.append(f"{slot}: missing {key_hint}")
            return
        _admit(slot, api_url, api_key, model, vendor, rate_cap)

    gateway_url = _get("AI_GATEWAY_URL").rstrip("/")
    gateway_token = _get("AI_GATEWAY_TOKEN")
    if gateway_url and gateway_token:
        try:
            parsed = urllib.parse.urlparse(gateway_url)
            valid = parsed.scheme in ("http", "https") and parsed.hostname
        except ValueError:
            valid = False
        if valid:
            _admit(
                "gateway.review", f"{gateway_url}/v1/chat/completions", gateway_token,
                model="review", vendor="", rate_cap=_gateway_rate_cap(rate_caps),
                exclude_vendors=sorted(excluded | {"openai"}),
            )
        else:
            skipped.append("gateway.review: invalid gateway URL")

    # Priority 1 & 2: OpenCode Go review_cross -> review_primary
    oc_base = _get("OPENCODE_BASE_URL") or DEFAULT_OPENCODE_GO_BASE_URL
    oc_url = _opencode_chat_url(oc_base)
    oc_key = _get("OPENCODE_API_KEY")
    oc_rate = (rate_caps.get("opencode_go") or {}).get("standard") or [1.0, 4.0]

    cross_model = _get("OPENCODE_CROSS_REVIEW_MODEL")
    if cross_model:
        _consider(
            "opencode.review_cross",
            api_url=oc_url,
            api_key=oc_key,
            model=cross_model,
            rate_cap=oc_rate,
            key_hint="OPENCODE_API_KEY",
        )

    primary_model = _get("OPENCODE_REVIEW_MODEL")
    if primary_model:
        _consider(
            "opencode.review_primary",
            api_url=oc_url,
            api_key=oc_key,
            model=primary_model,
            rate_cap=oc_rate,
            key_hint="OPENCODE_API_KEY",
        )

    # Priority 3: Anthropic or Gemini through existing QuantAIService api-tier-models roster + budget admission
    for provider_key, key_names, url_builder, default_cap in (
        (
            "anthropic",
            ("ANTHROPIC_API_KEY", "AI_SERVICE_ANTHROPIC_API_KEY"),
            lambda m: ANTHROPIC_MESSAGES_URL,
            [4.0, 20.0],
        ),
        (
            "gemini",
            ("GEMINI_API_KEY", "AI_SERVICE_GEMINI_API_KEY"),
            lambda m: f"{GEMINI_MODELS_BASE_URL}/{urllib.parse.quote(m, safe='')}:generateContent",
            [1.5, 7.5],
        ),
    ):
        prov_tiers = tier_models.get(provider_key)
        if not isinstance(prov_tiers, dict):
            continue
        models_list = prov_tiers.get("standard") or prov_tiers.get("simple") or []
        if not isinstance(models_list, list) or not models_list:
            continue
        chosen_model = str(models_list[0]).strip()
        if not chosen_model:
            continue
        prov_cap = (rate_caps.get(provider_key) or {}).get("standard") or default_cap
        prov_key = _get(*key_names)
        _consider(
            f"quant_api.{provider_key}",
            api_url=url_builder(chosen_model),
            api_key=prov_key,
            model=chosen_model,
            rate_cap=prov_cap,
            key_hint=key_names[0],
        )

    # Priority 4: Existing AGENTOPS_BRIEF_* read-only endpoint in coordinator env
    brief_url = _get("AGENTOPS_BRIEF_API_URL")
    brief_key = _get("AGENTOPS_BRIEF_API_KEY")
    brief_model = _get("AGENTOPS_BRIEF_MODEL") or ("deepseek-flash" if brief_url else "")
    if brief_url and brief_model:
        brief_vendor = vendor_from_model_id(brief_model) or resolve_vendor(model=brief_model, api_url=brief_url)
        brief_cap = (rate_caps.get(brief_vendor) or {}).get("standard") or (rate_caps.get("deepseek") or {}).get("standard") or [1.0, 4.0]
        _consider(
            "agentops_brief",
            api_url=brief_url,
            api_key=brief_key,
            model=brief_model,
            rate_cap=brief_cap,
            key_hint="AGENTOPS_BRIEF_API_KEY",
            allow_host_fallback=True,
        )

    return candidates, skipped, budget_blocked


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def _severity_from_body(body: str) -> int | None:
    worst: int | None = None
    text = str(body or "")
    patterns = (
        r"\*\*\[(CRITICAL|HIGH|MEDIUM|LOW|P[0-3])\]\*\*",
        r"· \*\*(Critical|High|Medium|Low)\*\*",
        r"badge/(P[0-3])-",
    )
    for pat in patterns:
        for m in re.finditer(pat, text, re.I):
            lvl = SEVERITY.get(m.group(1).upper())
            if lvl is not None and (worst is None or lvl < worst):
                worst = lvl
    return worst


def _worst_severity(levels: list[int | None]) -> int | None:
    valid = [lvl for lvl in levels if isinstance(lvl, int)]
    return min(valid) if valid else None


def evaluate_receipt_verdict(
    login: str,
    review: dict,
    body: str,
    posted: str | None,
    *,
    sha: str,
    now_dt: datetime | None = None,
    max_age_hours: float = 168,
    blocking_threshold: str = "P1",
    vendor_map: dict[str, str] | None = None,
) -> dict:
    """Normalize a GitHub reviewer bot receipt on `sha` into a cross-vendor quorum verdict."""
    now_dt = now_dt or datetime.now(timezone.utc)
    vendor = resolve_vendor(
        login=login,
        provider=str(review.get("provider") or ""),
        model=str(review.get("model") or ""),
        explicit_vendor=str(review.get("vendor") or ""),
        vendor_map=vendor_map,
    )
    base = {
        "source": "github_receipt",
        "reviewer": login,
        "vendor": vendor,
        "model": str(review.get("model") or ""),
        "should_be_red": False,
        "max_severity": "NONE",
        "reason": "",
    }
    if review.get("commit_sha") != sha:
        return {**base, "state": "stale", "reason": "receipt targets a different commit"}
    status = str(review.get("status") or "").strip().lower()
    if status in ("running", "pending", "in_progress", "queued"):
        return {**base, "state": "pending", "reason": f"review status is {status}"}
    if status != "completed":
        return {**base, "state": "block", "max_severity": "UNKNOWN", "reason": f"unexpected review status ({status or 'empty'})"}
    posted_dt = _parse_iso(posted)
    if posted_dt is not None and (now_dt - posted_dt) > timedelta(hours=float(max_age_hours)):
        return {**base, "state": "expired", "reason": "receipt expired"}

    coverage = review.get("coverage")
    if isinstance(coverage, str) and coverage.strip() and coverage.strip().lower() not in COMPLETE_COVERAGE:
        return {**base, "state": "block", "max_severity": "UNKNOWN", "reason": f"incomplete coverage ({coverage.strip()})"}

    if review.get("should_be_red") is True or str(review.get("tier") or "").strip().upper() == "RED":
        return {
            **base,
            "state": "block",
            "should_be_red": True,
            "max_severity": "HIGH",
            "reason": f"{login} flagged this PR as RED",
        }

    limit = SEVERITY.get(str(blocking_threshold).upper(), SEVERITY["P1"])
    levels: list[int | None] = []
    max_sev_raw = str(review.get("max_severity") or "").strip().upper()
    if max_sev_raw and max_sev_raw not in CLEAN_SEVERITY_LABELS:
        if max_sev_raw in SEVERITY:
            levels.append(SEVERITY[max_sev_raw])
        else:
            return {**base, "state": "block", "max_severity": "UNKNOWN", "reason": f"unrecognized max_severity ({max_sev_raw})"}

    findings = review.get("findings")
    unknown_finding_sev = False
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            s = str(item.get("severity") or "").strip().upper()
            if s in SEVERITY:
                levels.append(SEVERITY[s])
            else:
                unknown_finding_sev = True

    unresolved = review.get("unresolved_findings")
    has_unresolved = (unresolved is True) or (isinstance(unresolved, int) and not isinstance(unresolved, bool) and unresolved > 0)
    if has_unresolved:
        body_lvl = _severity_from_body(body)
        if body_lvl is not None:
            levels.append(body_lvl)

    worst = _worst_severity(levels)
    if unknown_finding_sev:
        return {**base, "state": "block", "max_severity": "UNKNOWN", "reason": f"{login} reported finding with unknown severity"}
    if worst is not None and worst <= limit:
        sev_name = SEVERITY_CANON[worst]
        return {**base, "state": "block", "max_severity": sev_name, "reason": f"{login} reported {sev_name} finding"}
    if has_unresolved and worst is None:
        return {**base, "state": "block", "max_severity": "UNKNOWN", "reason": f"{login} reported unresolved findings without readable severity"}

    sev_label = SEVERITY_CANON[worst] if worst is not None else "NONE"
    return {**base, "state": "approve", "max_severity": sev_label, "reason": "no HIGH/blocking finding"}


def parse_api_review_response(
    raw_text: str,
    *,
    reviewer: str,
    vendor: str,
    blocking_threshold: str = "P1",
) -> dict:
    """Parse structured JSON returned by an independent read-only API reviewer (fail-closed)."""
    base = {
        "source": "api_reviewer",
        "reviewer": reviewer,
        "vendor": vendor,
        "should_be_red": False,
        "max_severity": "UNKNOWN",
        "reason": "",
    }
    text = str(raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return {**base, "state": "block", "reason": f"{reviewer} returned non-JSON review response"}
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return {**base, "state": "block", "reason": f"{reviewer} returned malformed JSON"}
    if not isinstance(data, dict):
        return {**base, "state": "block", "reason": f"{reviewer} response was not a JSON object"}

    summary = re.sub(r"\s+", " ", str(data.get("summary") or "")).strip()[:200]
    should_be_red = data.get("should_be_red") is True
    if should_be_red:
        return {
            **base,
            "state": "block",
            "should_be_red": True,
            "max_severity": "HIGH",
            "reason": summary or f"{reviewer} judged PR should be RED",
        }

    verdict = str(data.get("verdict") or "").strip().lower()
    limit = SEVERITY.get(str(blocking_threshold).upper(), SEVERITY["P1"])
    levels: list[int | None] = []
    max_sev_raw = str(data.get("max_severity") or "").strip().upper()
    if max_sev_raw in SEVERITY:
        levels.append(SEVERITY[max_sev_raw])
    elif max_sev_raw not in CLEAN_SEVERITY_LABELS:
        return {**base, "state": "block", "reason": f"{reviewer} returned unknown max_severity ({max_sev_raw})"}

    findings = data.get("findings")
    if findings is not None and not isinstance(findings, list):
        return {**base, "state": "block", "reason": f"{reviewer} returned invalid findings list"}
    for item in (findings or []):
        if not isinstance(item, dict):
            return {**base, "state": "block", "reason": f"{reviewer} returned invalid finding entry"}
        sev = str(item.get("severity") or "").strip().upper()
        if sev not in SEVERITY:
            return {**base, "state": "block", "reason": f"{reviewer} finding missing valid severity"}
        levels.append(SEVERITY[sev])

    worst = _worst_severity(levels)
    sev_label = SEVERITY_CANON[worst] if worst is not None else "NONE"
    if worst is not None and worst <= limit:
        return {
            **base,
            "state": "block",
            "max_severity": sev_label,
            "reason": summary or f"{reviewer} reported {sev_label} finding",
        }
    if verdict != "approve":
        return {
            **base,
            "state": "block",
            "max_severity": sev_label,
            "reason": summary or f"{reviewer} verdict was `{verdict or 'empty'}`",
        }
    return {
        **base,
        "state": "approve",
        "max_severity": sev_label,
        "reason": summary or "no HIGH/blocking finding",
    }


def build_diff_excerpt(pr_files: list[dict], *, redact_fn=None, budget: int = 12000) -> str:
    chunks: list[str] = []
    remaining = budget
    for f in (pr_files or [])[:20]:
        fname = str(f.get("filename") or "")
        status = str(f.get("status") or "modified")
        patch = str(f.get("patch") or "")
        if redact_fn is not None:
            patch = redact_fn(patch)
        entry = f"--- {fname} ({status}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})\n{patch[:1800]}"
        if len(entry) > remaining:
            entry = entry[:remaining]
        chunks.append(entry)
        remaining -= len(entry)
        if remaining <= 0:
            break
    return "\n".join(chunks).strip()


def _call_model_http_with_meta(
    api_url: str,
    api_key: str,
    model: str,
    sys_prompt: str,
    user_prompt: str,
    timeout: float = 20.0,
    max_tokens: int = 400,
) -> tuple[str, str]:
    """Call OpenAI-compatible (incl. OpenCode Go / DeepSeek), Anthropic, or Gemini HTTP API.

    Returns `(response_text, reported_model_id)`.
    """
    parsed = urllib.parse.urlparse(api_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("invalid reviewer API URL")
    host = (parsed.hostname or "").lower()

    if "generativelanguage.googleapis.com" in host and ":generateContent" in parsed.path:
        body = {
            "system_instruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key, "User-Agent": "agentops-autoland"}
        req = urllib.request.Request(api_url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8", "replace"))
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        reported = str(data.get("modelVersion") or model).strip()
        return text, reported

    if (host == "api.anthropic.com" or host.endswith(".anthropic.com")) and "/messages" in parsed.path:
        body = {
            "model": strip_harness_prefix(model),
            "system": sys_prompt,
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "agentops-autoland",
        }
        req = urllib.request.Request(api_url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8", "replace"))
        blocks = data.get("content") or []
        text = "".join(
            str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        reported = str(data.get("model") or model).strip()
        return text, reported

    wire_model = strip_harness_prefix(model) if (host == "opencode.ai" or host.endswith(".opencode.ai")) else model
    body = {
        "model": wire_model,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if wire_model.lower().startswith("deepseek") or host == "deepseek.com" or host.endswith(".deepseek.com"):
        body["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        api_url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "agentops-autoland",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status}")
        data = json.loads(resp.read().decode("utf-8", "replace"))
    text = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
    reported = str(data.get("model") or wire_model).strip()
    return text, reported


def _call_model_http(
    api_url: str,
    api_key: str,
    model: str,
    sys_prompt: str,
    user_prompt: str,
    timeout: float = 20.0,
    max_tokens: int = 400,
) -> str:
    text, _ = _call_model_http_with_meta(
        api_url, api_key, model, sys_prompt, user_prompt, timeout=timeout, max_tokens=max_tokens
    )
    return text


def call_gateway_review(
    url: str, token: str, sys_prompt: str, user_prompt: str, *,
    timeout: float, temperature: float = 0.0, max_tokens: int = 400,
) -> tuple[str, dict]:
    """Return review content and hop identity from the same gateway response."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("invalid gateway URL")
    body = {
        "model": "review", "stream": False, "temperature": temperature,
        "max_tokens": max_tokens, "thinking": {"type": "disabled"},
        "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
    }
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "agentops-autoland"},
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        response = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as err:
        err.close()  # ResourceWarning would otherwise include the server's reason phrase.
        raise
    with response as resp:
        if not 200 <= resp.status < 300 or hasattr(req, "redirect_dict") or getattr(resp, "url", url) != url:
            raise RuntimeError("gateway request failed")
        headers = {}
        for name, value in getattr(resp, "headers", {}).items():
            key = name.lower()
            if key in ("x-gateway-vendor", "x-gateway-model"):
                if key in headers or "," in value:
                    raise ValueError("ambiguous gateway headers")
                headers[key] = value.strip()
        data = json.loads(resp.read().decode("utf-8", "replace"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
    return content if isinstance(content, str) else "", headers


def _gateway_verdict(endpoint: dict, sys_prompt: str, user_prompt: str, timeout: float,
                     blocking_threshold: str, review_fn) -> dict:
    # A skipped attempt is cached and charged but never votes in the quorum.
    skipped = {
        "source": "api_reviewer", "source_slot": "gateway.review", "reviewer": "gateway.review",
        "model": "review", "vendor": "", "state": "skipped",
        "estimated_cost_usd": endpoint["estimated_cost_usd"],
    }
    try:
        if review_fn is None:
            raw, headers = call_gateway_review(
                endpoint["api_url"], endpoint["api_key"], sys_prompt, user_prompt, timeout=timeout,
            )
        else:
            raw, headers = review_fn(endpoint, sys_prompt, user_prompt)
        model = headers.get("x-gateway-model", "")
        vendor = canonical_vendor(headers.get("x-gateway-vendor", ""))
        # Both resolvers can pass through arbitrary provider prefixes. Require a known vendor.
        if (vendor not in _VENDOR_ALIASES.values() or vendor_from_model_id(model) != vendor
                or endpoint["api_key"] in model):
            return {**skipped, "reason": "missing or inconsistent vendor/model headers"}
        if vendor in endpoint["exclude_vendors"]:
            return {**skipped, "reason": "excluded vendor"}
        verdict = parse_api_review_response(
            raw, reviewer=f"{vendor}:{model}", vendor=vendor, blocking_threshold=blocking_threshold,
        )
        verdict["reason"] = verdict["reason"].replace(endpoint["api_key"], "[redacted]")
        return {**skipped, **verdict, "reported_model": model}
    except Exception as err:
        return {**skipped, "reason": f"request failed ({type(err).__name__})"}


def run_api_reviewer(
    endpoint: dict,
    *,
    repo: str,
    pr_num: int,
    tier_reasons: list[str],
    pr_files: list[dict],
    ci_summary: str = "",
    blocking_threshold: str = "P1",
    redact_fn=None,
    review_fn=None,
    timeout: float = 20.0,
) -> dict:
    """Execute one single-shot read-only AI review on the redacted PR diff (fail-closed)."""
    api_url = str(endpoint.get("api_url") or "").strip()
    api_key = str(endpoint.get("api_key") or "").strip()
    model = str(endpoint.get("model") or "").strip()
    source_slot = str(endpoint.get("source_slot") or "configured").strip()
    est_cost = float(endpoint.get("estimated_cost_usd") or 0.0)
    gateway = source_slot == "gateway.review"
    vendor = "" if gateway else resolve_vendor(
        model=model,
        api_url=api_url,
        explicit_vendor=str(endpoint.get("vendor") or ""),
    )
    reviewer = f"{vendor or 'unknown'}:{model or 'api-reviewer'}"
    if not vendor and not gateway:
        return {
            "source": "api_reviewer",
            "source_slot": source_slot,
            "reviewer": reviewer,
            "model": model,
            "vendor": "",
            "state": "block",
            "should_be_red": False,
            "max_severity": "UNKNOWN",
            "estimated_cost_usd": est_cost,
            "reason": "cannot identify distinct model vendor from resolved model id",
        }
    excerpt = build_diff_excerpt(pr_files, redact_fn=redact_fn)
    if not excerpt:
        return {
            "source": "api_reviewer",
            "source_slot": source_slot,
            "reviewer": reviewer,
            "model": model,
            "vendor": vendor,
            "state": "block",
            "should_be_red": False,
            "max_severity": "UNKNOWN",
            "estimated_cost_usd": est_cost,
            "reason": "empty diff excerpt for secondary reviewer",
        }
    sys_prompt = (
        "You are an independent read-only security and governance reviewer auditing a YELLOW-tier PR "
        "for auto-approval. Rely ONLY on the provided changed paths and git diff. "
        "Reply with STRICT JSON only (no markdown): "
        '{"verdict":"approve"|"block","max_severity":"NONE"|"LOW"|"MEDIUM"|"HIGH"|"CRITICAL",'
        '"should_be_red":true|false,"summary":"<=120 chars","findings":[{"severity":"HIGH|CRITICAL|MEDIUM|LOW","file":"...","message":"..."}]}. '
        "Set should_be_red=true if the diff touches money/trading (live switches, limits, approval files, risk tier, unattended funds-path code), "
        "production deploys, secrets/IAM, or loosens any safety or governance rule. "
        "Set verdict='block' if should_be_red=true or any HIGH/CRITICAL defect exists."
    )
    user_prompt = (
        f"Repo: {repo}#{pr_num}\n"
        f"Classifier tier: YELLOW ({'; '.join(tier_reasons)})\n"
        f"CI status: {ci_summary or 'green'}\n\n"
        f"Diff excerpt:\n{excerpt}"
    )
    if gateway:
        return _gateway_verdict(endpoint, sys_prompt, user_prompt, timeout, blocking_threshold, review_fn)
    reported_model = model
    try:
        if review_fn is not None:
            raw = review_fn(endpoint, sys_prompt, user_prompt)
            if isinstance(raw, dict):
                if isinstance(raw.get("_reported_model"), str) and raw["_reported_model"].strip():
                    reported_model = raw["_reported_model"].strip()
                    raw = {k: v for k, v in raw.items() if k != "_reported_model"}
                raw = json.dumps(raw)
        else:
            if not api_url or not api_key or not model:
                return {
                    "source": "api_reviewer",
                    "source_slot": source_slot,
                    "reviewer": reviewer,
                    "model": model,
                    "vendor": vendor,
                    "state": "block",
                    "should_be_red": False,
                    "max_severity": "UNKNOWN",
                    "estimated_cost_usd": est_cost,
                    "reason": "secondary reviewer endpoint incomplete",
                }
            raw, reported_model = _call_model_http_with_meta(
                api_url, api_key, model, sys_prompt, user_prompt, timeout=timeout
            )
    except Exception as err:
        return {
            "source": "api_reviewer",
            "source_slot": source_slot,
            "reviewer": reviewer,
            "model": model,
            "vendor": vendor,
            "state": "block",
            "should_be_red": False,
            "max_severity": "UNKNOWN",
            "estimated_cost_usd": est_cost,
            "reason": f"{reviewer} failed ({type(err).__name__})",
        }

    # Re-verify vendor at runtime against the model reported by the endpoint.
    runtime_vendor = vendor_from_model_id(reported_model) or vendor
    effective_reviewer = f"{runtime_vendor}:{reported_model or model}"
    parsed = parse_api_review_response(
        str(raw or ""),
        reviewer=effective_reviewer,
        vendor=runtime_vendor,
        blocking_threshold=blocking_threshold,
    )
    parsed["source_slot"] = source_slot
    parsed["model"] = model
    parsed["reported_model"] = reported_model
    parsed["estimated_cost_usd"] = est_cost
    return parsed


def evaluate_yellow_quorum(verdicts: list[dict]) -> dict:
    """Evaluate collected verdicts on a YELLOW PR head.

    Returns dict with:
      decision: 'approve' | 'wait' | 'need_more' | 'escalate_yellow' | 'escalate_red'
      vendors: sorted list of distinct approving known vendors
      reason: human-readable explanation
      blockers: list of blocking verdict descriptions
    """
    red_hits = [v for v in verdicts if v.get("should_be_red") is True]
    if red_hits:
        reasons = [f"{v.get('reviewer')}: {v.get('reason')}" for v in red_hits]
        return {
            "decision": "escalate_red",
            "vendors": [],
            "reason": "independent AI reviewer upgraded PR to RED: " + "; ".join(reasons),
            "blockers": reasons,
        }

    blocks = [v for v in verdicts if v.get("state") == "block"]
    approves = [v for v in verdicts if v.get("state") == "approve"]
    pendings = [v for v in verdicts if v.get("state") == "pending"]

    if blocks:
        block_notes = [
            f"{v.get('reviewer')} ({v.get('vendor') or 'unknown'}): {v.get('reason') or v.get('max_severity')}"
            for v in blocks
        ]
        if approves:
            ok_names = ", ".join(sorted({str(v.get("reviewer") or "") for v in approves if v.get("reviewer")}))
            why = f"YELLOW AI reviewers disagreed ({ok_names} clean; blocked by {'; '.join(block_notes)})"
        else:
            why = f"YELLOW AI reviewer reported HIGH/blocking finding ({'; '.join(block_notes)})"
        return {
            "decision": "escalate_yellow",
            "vendors": sorted({str(v["vendor"]) for v in approves if v.get("vendor")}),
            "reason": why,
            "blockers": block_notes,
        }

    if pendings:
        who = ", ".join(str(v.get("reviewer") or "reviewer") for v in pendings)
        return {
            "decision": "wait",
            "vendors": sorted({str(v["vendor"]) for v in approves if v.get("vendor")}),
            "reason": f"waiting for in-progress reviewer(s): {who}",
            "blockers": [],
        }

    approved_vendors = sorted({str(v["vendor"]) for v in approves if v.get("vendor")})
    if len(approved_vendors) >= 2:
        return {
            "decision": "approve",
            "vendors": approved_vendors,
            "reason": f"YELLOW auto-approved by 2 independent vendors ({', '.join(approved_vendors)})",
            "blockers": [],
        }

    return {
        "decision": "need_more",
        "vendors": approved_vendors,
        "reason": f"only {len(approved_vendors)} distinct approving vendor(s) so far",
        "blockers": [],
    }
