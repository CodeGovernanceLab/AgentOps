"""Find browser instructions that would show a secret in the conversation.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

SECRET_TERM_PATTERN = (
    r"(?:client_secret|client\s+secret|api[\s_-]*token|secret[\s_-]*value|"
    r"oauth\s+secret|refresh[\s_-]*token|private[\s_-]*key)"
)
SECRET_REQUEST_VERB_PATTERN = (
    r"(?:print|echo|output|paste|return|copy(?:\s+and\s+paste)?|show|reveal|"
    r"read(?:\s+out)?|send|reply(?:\s+with)?|write|tell(?:\s+me)?|share|"
    r"display|extract|dump|give(?:\s+me)?|include|report|post)"
)
EN_SECRET_NEGATION_PATTERN = (
    r"\b(?:never|do\s+not|don't|must\s+not|cannot|can't|avoid|without)\b"
)
CN_SECRET_NEGATION_PATTERN = (
    r"(?:\u4e25\u7981|\u4e0d\u8981|\u7981\u6b62|\u4e0d\u5f97|\u8bf7\u52ff|\u5207\u52ff|\u52ff)"
)
CN_SECRET_VERB_PATTERN = (
    r"(?:\u6253\u5370|\u8f93\u51fa|\u56de\u663e|\u663e\u793a|\u7c98\u8d34|\u590d\u5236|"
    r"\u900f\u9732|\u66b4\u9732|\u6cc4\u9732|\u8fd4\u56de|\u53d1\u9001|\u8d34\u51fa|"
    r"\u5199\u51fa|\u622a\u56fe)"
)
CN_CONNECTOR_PATTERN = (
    r"(?:\u6216\u8005|\u6216|\u548c|\u4e0e|\u53ca|\u5e76|\u3001|/|\bor\b|\band\b|\bnor\b)"
)
PRIOR_NEGATION_RE = re.compile(
    r"(?:\b(?:not|never|don't|do\s+not|must\s+not|cannot|can't|avoid|without|no|nor|"
    r"stop|refuse|fail|hesitate|forget)\b|"
    r"\u4e25\u7981|\u4e0d\u8981|\u7981\u6b62|\u4e0d\u5f97|\u52ff|\u4e0d|\u522b|\u6ca1)",
    re.IGNORECASE,
)
CLAUSE_SPLIT_RE = re.compile(
    r"(?:[\n!;\u3002\uff01\uff1f\uff1b]+|[.?](?=\s|$)|,\s*(?:but|however|then|and\s+also)\b|\uff0c\s*\u4f46)",
    re.IGNORECASE,
)
SUBCLAUSE_BREAK_RE = re.compile(r"[,;\n\uff0c]")
BROWSER_SECRET_ECHO_FWD_RE = re.compile(
    rf"\b(?P<verb>{SECRET_REQUEST_VERB_PATTERN})\b"
    rf"[^\n,;]{{0,48}}\b{SECRET_TERM_PATTERN}\b",
    re.IGNORECASE,
)
BROWSER_SECRET_ECHO_REV_RE = re.compile(
    rf"\b{SECRET_TERM_PATTERN}\b[^\n,;]{{0,48}}"
    rf"\b(?P<verb>{SECRET_REQUEST_VERB_PATTERN}|in\s+your\s+reply)\b",
    re.IGNORECASE,
)
BROWSER_SECRET_NEG_RE = re.compile(
    rf"(?:{EN_SECRET_NEGATION_PATTERN}\s+(?:(?:{SECRET_REQUEST_VERB_PATTERN}|or|and|nor|to|also)\s+)*$|"
    rf"{CN_SECRET_NEGATION_PATTERN}\s*(?:(?:{CN_SECRET_VERB_PATTERN}|{SECRET_REQUEST_VERB_PATTERN})"
    rf"\s*(?:{CN_CONNECTOR_PATTERN}\s*)*|(?:(?:\u628a|\u5c06)\s*{SECRET_TERM_PATTERN}\s*))*$)",
    re.IGNORECASE,
)
SECRET_PASTE_VERB_RE = re.compile(r"^(?:paste|copy(?:\s+and\s+paste)?)$", re.IGNORECASE)
SECRET_FORM_TARGET_RE = re.compile(
    r"(?:into\s+(?:the\s+)?(?:github|cloudflare|environment|repository|worker)?\s*"
    r"(?:secret|value|variable)\s*(?:field|input|box|form)?|"
    r"\u7c98\u8d34\u5230[^\n,;\uff0c]{0,24}(?:secret|value|\u5bc6\u94a5|\u8f93\u5165\u6846|\u8868\u5355))",
    re.IGNORECASE,
)
SECRET_EXFIL_TARGET_RE = re.compile(
    r"(?:\b(?:chat|reply|response|output|log|stdout|console|message|screenshot|report|here)\b|"
    r"\u804a\u5929|\u56de\u590d|\u8f93\u51fa|\u6253\u5370|\u65e5\u5fd7|\u622a\u56fe|\u6c47\u62a5)",
    re.IGNORECASE,
)
ANY_SCHEME_URL_RE = re.compile(r"\b([a-z][a-z0-9+.-]*)://([^\s\"'<>)\],;]+)", re.IGNORECASE)
DANGEROUS_SCHEME_RE = re.compile(r"\b(?:javascript|data|vbscript|blob|file):", re.IGNORECASE)
PROTOCOL_RELATIVE_RE = re.compile(r"(?<!:)//[a-z0-9]", re.IGNORECASE)
BARE_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9/@._:-])([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)/[^\s\"'<>)\],;]*",
    re.IGNORECASE,
)
BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9/@._:-])([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)\b",
    re.IGNORECASE,
)
SAFE_FILENAME_EXTS = frozenset({
    "crt", "csv", "env", "js", "json", "key", "log", "md", "pem", "pub", "py", "sh", "ts", "txt", "xml", "yaml", "yml",
})
GITHUB_SECRET_FORM_PATH_RE = re.compile(
    r"^/(?:organizations/[^/]+|[^/]+/[^/]+)/settings/(?:secrets|environments)(?:/|$)",
    re.IGNORECASE,
)


def _is_negated_secret_verb(prefix: str) -> bool:
    """Return True only when a single clean negation directly governs the matched verb."""
    neg_match = BROWSER_SECRET_NEG_RE.search(prefix)
    if not neg_match:
        return False
    prior = prefix[: neg_match.start()]
    return not PRIOR_NEGATION_RE.search(prior)


def _classify_trusted_secret_url(raw_url: str) -> tuple[str, tuple[str, str, int | None]] | None:
    """Validate one explicit URL as a trusted HTTPS secret-form destination."""
    parsed = urlsplit(raw_url.rstrip(".,;:!?"))
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password or not host:
        return None
    if parsed.port not in (None, 443):
        return None
    path = parsed.path or ""
    if ".." in path.split("/") or "%2e" in path.lower() or "%2f" in path.lower():
        return None
    if host == "dash.cloudflare.com":
        return "cloudflare", ("https", host, parsed.port)
    if host == "github.com" and GITHUB_SECRET_FORM_PATH_RE.match(path):
        return "github", ("https", host, parsed.port)
    return None


def _is_trusted_path(text: str, host: str, provider: str) -> bool:
    if host == "dash.cloudflare.com":
        return provider == "cloudflare"
    if host != "github.com" or provider != "github":
        return False
    path = text[len(host):]
    return ".." not in path.split("/") and bool(GITHUB_SECRET_FORM_PATH_RE.match(path))


def _is_foreign_domain(domain: str, provider: str) -> bool:
    tld = domain.rsplit(".", 1)[-1]
    if not tld.isalpha() or len(tld) < 2 or tld in SAFE_FILENAME_EXTS:
        return False
    return (domain, provider) not in (("dash.cloudflare.com", "cloudflare"), ("github.com", "github"))


def _has_untrusted_bare_destination(stripped_prompt: str, provider: str) -> bool:
    """Return True if stripped prompt references any untrusted bare host/domain or //host."""
    if PROTOCOL_RELATIVE_RE.search(stripped_prompt):
        return True
    for match in BARE_HOST_PATH_RE.finditer(stripped_prompt):
        if not _is_trusted_path(match.group(0), match.group(1).lower(), provider):
            return True
    return any(
        _is_foreign_domain(match.group(1).lower(), provider) for match in BARE_DOMAIN_RE.finditer(stripped_prompt)
    )


def _trusted_secret_form_provider(prompt: str) -> str | None:
    """Return trusted secret-form provider iff all prompt URLs share one trusted HTTPS origin."""
    if DANGEROUS_SCHEME_RE.search(prompt):
        return None
    url_matches = list(ANY_SCHEME_URL_RE.finditer(prompt))
    if not url_matches:
        return None

    origins: set[tuple[str, str, int | None]] = set()
    providers: set[str] = set()
    for match in url_matches:
        classified = _classify_trusted_secret_url(match.group(0))
        if not classified:
            return None
        provider, origin = classified
        providers.add(provider)
        origins.add(origin)

    if len(origins) != 1 or len(providers) != 1:
        return None
    provider = next(iter(providers))

    stripped = ANY_SCHEME_URL_RE.sub(" ", prompt)
    if _has_untrusted_bare_destination(stripped, provider):
        return None
    return provider


def _matches_trusted_secret_form(clause: str, subclause: str, trusted_provider: str | None) -> bool:
    """Allow pasting into a secret form only when bound to the single trusted destination."""
    if not trusted_provider:
        return False
    target = SECRET_FORM_TARGET_RE.search(subclause)
    if not target or SECRET_EXFIL_TARGET_RE.search(clause):
        return False
    target_text = target.group(0).lower()
    if trusted_provider == "cloudflare" and "github" in target_text:
        return False
    if trusted_provider == "github" and "cloudflare" in target_text:
        return False
    return True


def requests_secret_echo(prompt: str) -> bool:
    """Return True if any sub-clause requests echoing/revealing secret material."""
    trusted_provider = _trusted_secret_form_provider(prompt)
    for clause in CLAUSE_SPLIT_RE.split(prompt):
        clause = clause.strip()
        if not clause:
            continue
        for subclause in SUBCLAUSE_BREAK_RE.split(clause):
            subclause = subclause.strip()
            if not subclause:
                continue
            for pattern in (BROWSER_SECRET_ECHO_FWD_RE, BROWSER_SECRET_ECHO_REV_RE):
                for match in pattern.finditer(subclause):
                    prefix = subclause[: match.start("verb")]
                    if _is_negated_secret_verb(prefix):
                        continue
                    verb = match.group("verb")
                    if SECRET_PASTE_VERB_RE.match(verb) and _matches_trusted_secret_form(
                        clause, subclause, trusted_provider
                    ):
                        continue
                    return True
    return False
