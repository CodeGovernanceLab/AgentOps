"""Inspect shell commands that create or widen cloud resources.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from pathlib import Path

from cloud_names import validate_resource_name, validate_secret_name
from shell_text import split_shell_segments, strip_wrappers

GCLOUD_GLOBAL_VALUE_FLAGS = frozenset({
    "--account", "--billing-project", "--configuration", "--flags-file",
    "--format", "--impersonate-service-account", "--project", "--trace-token",
    "--user-output-enabled", "--verbosity",
})
GCLOUD_BOOL_FLAGS = frozenset({
    "--allow-unauthenticated", "--async", "--clear-env-vars", "--clear-labels",
    "--clear-secrets", "--cpu-boost", "--cpu-throttling", "--enable-cloud-apis",
    "--gen2", "--http2", "--log-http", "--no-allow-unauthenticated",
    "--no-cpu-boost", "--no-cpu-throttling", "--no-enable-cloud-apis",
    "--no-traffic", "--no-user-output-enabled", "--quiet", "--set-as-default",
    "--use-http2", "-q",
})
GCLOUD_VALUE_FLAGS = frozenset({
    "--account", "--add-volume", "--args", "--attribute-condition", "--attribute-mapping",
    "--billing-project", "--binary-authorization",
    "--command", "--concurrency", "--configuration", "--cpu", "--description",
    "--display-name", "--env-vars-file", "--execution-environment", "--folder",
    "--format", "--iam-account", "--image", "--impersonate-service-account", "--ingress",
    "--issuer-uri", "--key", "--labels", "--location", "--max-instances", "--max-retries",
    "--member", "--memory", "--min-instances", "--name", "--network", "--organization",
    "--parallelism", "--platform", "--port", "--project", "--region", "--revision-suffix",
    "--role", "--service-account", "--set-env-vars", "--set-secrets", "--source",
    "--subnet", "--tag", "--task-timeout", "--tasks", "--timeout",
    "--update-env-vars", "--update-labels", "--verbosity", "--vpc-connector",
    "--vpc-egress", "--workload-identity-pool", "--zone", "-l", "-n",
})
GH_SECRET_VALUE_FLAGS = frozenset({"-R", "--repo", "-e", "--env", "-o", "--org", "-a", "--app", "-b", "--body", "-f", "--env-file", "-v", "--visibility", "-r", "--repos"})
GH_SECRET_BOOL_FLAGS = frozenset({"--no-store", "--user"})
WRANGLER_BOOL_FLAGS = frozenset({
    "--experimental-backend", "--json", "--local", "--preview", "--remote",
})
WRANGLER_VALUE_FLAGS = frozenset({
    "--binding", "--config", "--env", "--jurisdiction", "--location",
    "--preview-id", "--production-branch", "--storage-class", "-c", "-e",
})
GCLOUD_CREATE_KINDS = {
    ("projects", "create"): "gcp-project",
    ("iam", "service-accounts", "create"): "gcp-service-account",
    ("run", "jobs", "create"): "gcp-cloud-run-job",
}
WRANGLER_CREATE_KINDS = {
    ("d1", "create"): "cf-d1",
    ("kv", "namespace", "create"): "cf-kv",
    ("r2", "bucket", "create"): "cf-r2",
    ("pages", "project", "create"): "cf-pages",
}


def _extract_positionals(
    tokens: list[str],
    *,
    value_flags: frozenset[str],
    bool_flags: frozenset[str],
) -> list[str]:
    """Return positional arguments while skipping flags and their values."""
    positionals: list[str] = []
    idx = 0
    end_of_flags = False
    while idx < len(tokens):
        tok = tokens[idx]
        if end_of_flags:
            positionals.append(tok)
            idx += 1
            continue
        if tok == "--":
            end_of_flags = True
            idx += 1
            continue
        if tok.startswith("-"):
            if "=" in tok or tok in bool_flags:
                idx += 1
                continue
            if tok in value_flags:
                idx += 2
                continue
            if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-"):
                remaining_non_flags = sum(1 for t in tokens[idx + 1 :] if not t.startswith("-"))
                if remaining_non_flags >= 2:
                    idx += 2
                    continue
            idx += 1
            continue
        positionals.append(tok)
        idx += 1
    return positionals


def _flag_value(tokens: list[str], start: int, names: tuple[str, ...]) -> str | None:
    idx = start
    while idx < len(tokens):
        tok = tokens[idx]
        for flag in names:
            if tok == flag and idx + 1 < len(tokens):
                return tokens[idx + 1]
            if tok.startswith(flag + "="):
                return tok.split("=", 1)[1]
        idx += 1
    return None


def _created_name(positionals: list[str], kinds: dict[tuple[str, ...], str]) -> list[str]:
    """Check the name after a create command listed in kinds."""
    for command, kind in kinds.items():
        size = len(command)
        if tuple(positionals[:size]) == command and len(positionals) > size:
            return validate_resource_name(positionals[size], kind)
    return []


def _project_binding(tokens: list[str]) -> list[str]:
    member = (_flag_value(tokens, 1, ("--member",)) or "").lower()
    role = (_flag_value(tokens, 1, ("--role",)) or "").lower()
    if member.startswith("serviceaccount:") and role in ("roles/owner", "roles/editor"):
        return [f"no-sa-owner-editor({role})"]
    return []


def _wif_provider(tokens: list[str], creates: bool) -> list[str]:
    condition = _flag_value(tokens, 1, ("--attribute-condition",))
    if condition is None and not creates:
        return []
    return [] if "refs/heads/main" in (condition or "") else ["wif-missing-main-ref(require-refs/heads/main)"]


def _run_deploy(tokens: list[str], service: str) -> list[str]:
    violations = validate_resource_name(service, "gcp-cloud-run")
    account = (_flag_value(tokens, 1, ("--service-account",)) or "").lower()
    if "compute@developer.gserviceaccount.com" in account or "appspot.gserviceaccount.com" in account:
        violations.append("cloud-run-default-sa-forbidden")
    if "--no-cpu-throttling" in tokens:
        violations.append("cloud-run-no-cpu-throttling-forbidden")
    limit = _flag_value(tokens, 1, ("--max-instances",))
    if limit and limit.isdigit() and int(limit) > 10:
        violations.append(f"cloud-run-max-instances-exceeded({limit}>10)")
    return violations


def _inspect_gcloud(tokens: list[str]) -> list[str]:
    """Parse gcloud resource-creation and IAM/WIF/FinOps commands."""
    words = _extract_positionals(
        tokens[1:],
        value_flags=GCLOUD_VALUE_FLAGS | GCLOUD_GLOBAL_VALUE_FLAGS,
        bool_flags=GCLOUD_BOOL_FLAGS,
    )
    if words[:1] in (["alpha"], ["beta"]):
        words = words[1:]
    if len(words) < 3:
        return []
    if words[:2] == ["projects", "add-iam-policy-binding"]:
        return _project_binding(tokens)
    if words[:4] == ["iam", "service-accounts", "keys", "create"]:
        return ["no-long-lived-gcp-sa-key(use-wif-oidc)"]
    if words[:3] == ["iam", "workload-identity-pools", "providers"] and words[3:4] in (["create-oidc"], ["update-oidc"]):
        return _wif_provider(tokens, creates=words[3] == "create-oidc")
    if words[:2] == ["run", "deploy"]:
        return _run_deploy(tokens, words[2])
    return _created_name(words, GCLOUD_CREATE_KINDS)


def _inspect_gh(tokens: list[str]) -> list[str]:
    """Block non-canonical secret/variable names on `gh secret set` and `gh variable set`."""
    positionals = _extract_positionals(
        tokens[1:],
        value_flags=GH_SECRET_VALUE_FLAGS,
        bool_flags=GH_SECRET_BOOL_FLAGS,
    )
    if len(positionals) >= 3 and positionals[0] in ("secret", "variable") and positionals[1] == "set":
        return validate_secret_name(positionals[2])
    return []


def _inspect_wrangler(tokens: list[str]) -> list[str]:
    """Parse wrangler resource-creation commands regardless of option placement."""
    words = _extract_positionals(
        tokens[1:],
        value_flags=WRANGLER_VALUE_FLAGS,
        bool_flags=WRANGLER_BOOL_FLAGS,
    )
    return _created_name(words, WRANGLER_CREATE_KINDS)


def _inspect_az(tokens: list[str]) -> list[str]:
    if tokens[1:3] != ["group", "create"]:
        return []
    return validate_resource_name(_flag_value(tokens, 3, ("-n", "--name")) or "", "azure-rg")


INSPECTORS: dict[str, Callable[[list[str]], list[str]]] = {
    "gcloud": _inspect_gcloud,
    "gh": _inspect_gh,
    "wrangler": _inspect_wrangler,
    "az": _inspect_az,
}


def _program(word: str) -> str:
    """Return the program name without its directory and package version."""
    if word.startswith("@"):
        word = word.rsplit("@", 1)[0] if word.count("@") >= 2 else word
    else:
        word = word.split("@", 1)[0]
    return Path(word).name


def inspect_cli_command(command: str, _depth: int = 0) -> list[str]:
    """Inspect shell commands creating cloud resources for naming violations."""
    if _depth > 3:
        return []
    violations: list[str] = []
    for segment in split_shell_segments(command):
        try:
            raw_tokens = shlex.split(segment)
        except ValueError:
            raw_tokens = segment.split()
        tokens, nested_cmds = strip_wrappers(raw_tokens)
        for nested in nested_cmds:
            violations.extend(inspect_cli_command(nested, _depth + 1))
        inspector = INSPECTORS.get(_program(tokens[0])) if len(tokens) >= 3 else None
        if inspector:
            violations.extend(inspector(tokens))
    return sorted(set(violations))
