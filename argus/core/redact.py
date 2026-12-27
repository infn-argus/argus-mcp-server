"""Hide credentials in what ARGUS returns to a chat.

Beamline repos and logs are read by tools that anyone with access to ARGUS can call, and now and then they
hold a password, a token or a password hash. Every tool result passes through ``redact`` before it leaves the
server (mcp_server/tools/registry.py), so the model, the chat and its history never get them.

Best effort: a secret under a name that does not say so is not recognised, and a base64 value of a Kubernetes
Secret or a YAML block (``password: |``) is not either. It does not replace keeping secrets out of git and out of the logs. What only names a
secret stays readable, because diagnosis needs it: ``secretName: olog-tls``, ``${DB_PASSWORD}``, a token URL.
"""

from __future__ import annotations

import re
from typing import Any

HIDDEN = "[hidden by ARGUS]"

# Names of settings that hold a credential. No quantifier before the word: results can be
# megabytes of text, and a prefix like [\w.-]* would make the search quadratic.
_KEY = (
    r"(?:password[_-]?hash|password|passwd|passphrase|_pwd|token|api[_-]?key|access[_-]?key|secret[_-]?key"
    r"|private[_-]?key|(?:client|jwt|refresh|session|shared)[_-]?secret)"
)
# What follows such a name without being a credential: a variable, a template, a placeholder, an empty
# value, a URL (the login in it is hidden below).
_REFERENCE = (
    r"\$[({]|\$[A-Z_][A-Z0-9_]*(?!\w)|\{\{|<[^>\n]{0,60}>|\[hidden|(?:null|none|true|false)(?![\w.\-])"
    r"|[a-z][a-z0-9+.\-]{0,20}://"
)
# Without quotes also: a YAML block, anchor or list, and a call or an index in source code.
_REFERENCE_UNQUOTED = _REFERENCE + r"|[{\[|>*&~]|[A-Za-z_][\w.]{0,80}[(\[]"
_SEPARATOR = r"[\"'\\]*[ \t]*[:=][ \t]*"
# A quoted value ends at the same quote with the same escaping (JSON inside a log line has \").
_VALUE = (
    r"(?:(?P<open>(?P<esc>\\*)(?P<quote>[\"']))(?!" + _REFERENCE + r")"
    r"(?P<quoted>(?:(?!(?<!\\)(?P=esc)(?P=quote))[^\n]){1,512})"
    r"|(?!" + _REFERENCE_UNQUOTED + r")(?P<bare>[^\s\"'\\]+))"
)

_KEY_VALUE = re.compile(rf"(?i:(?P<key>{_KEY}{_SEPARATOR})){_VALUE}")
# "secret:" and "*_secret:" mostly name a Kubernetes Secret; they hold one when the value is no such name.
_SECRET_VALUE = re.compile(rf"(?i:(?P<key>secret{_SEPARATOR})){_VALUE}")
_KEY_NAME = re.compile(rf"(?i){_KEY}$")
_SECRET_NAME = re.compile(r"(?i)secret$")
_IS_REFERENCE = re.compile(_REFERENCE)

_RESOURCE_NAME = re.compile(r"[a-z][a-z0-9]*(?:[-.][a-z0-9]+)*")
_RANDOM_PART = re.compile(r"(?=[a-z]*\d)[a-z0-9]{16,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-")

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), HIDDEN),
    # user:password@ and token@ in a URL: the user and the host stay
    (re.compile(r"(?<=://)([^/\s:@\"'\\]{1,256}):[^/\s@\"'\\]{1,256}@"), rf"\1:{HIDDEN}@"),
    (re.compile(r"(?<=://)[^/\s:@\"'\\]{20,256}@"), f"{HIDDEN}@"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]{16,}=*"), rf"\1 {HIDDEN}"),
    (re.compile(r"(?i)(--(?:[a-z]{1,20}-)?(?:password|token|api-key)[ \t]+)[^\s\"'\\\-\[][^\s\"'\\]*"), rf"\1{HIDDEN}"),
    (re.compile(r"\beyJ[\w\-]{10,}\.[\w\-]{10,}(?:\.[\w\-]*)?"), HIDDEN),  # JWT
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w\-]{16,}|xox[abprs]-[\w\-]{10,}"
                r"|AKIA[0-9A-Z]{16}|sk-[\w\-]{20,})"), HIDDEN),
    (re.compile(r"\$2[abxy]?\$\d\d\$[./A-Za-z0-9]{53}|\$[156]\$[^\s\"'$\\]{1,40}\$[./A-Za-z0-9]{20,}"), HIDDEN),
]


def _names_a_secret(value: str) -> bool:
    """True for the name of a Kubernetes Secret (lab1-git-credentials), False for random characters."""
    return bool(_RESOURCE_NAME.fullmatch(value)) and not _RANDOM_PART.search(value)


def _hide(match: re.Match[str]) -> str:
    return f"{match['key']}{match['open'] or ''}{HIDDEN}"


def _hide_unless_a_name(match: re.Match[str]) -> str:
    value = match["quoted"] or match["bare"].rstrip(",;)}]")
    return match[0] if _names_a_secret(value) else _hide(match)


def redact_text(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return _SECRET_VALUE.sub(_hide_unless_a_name, _KEY_VALUE.sub(_hide, text))


def _holds_credential(key: Any, value: Any) -> bool:
    if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
        return False
    text = str(value)
    if _IS_REFERENCE.match(text):
        return False
    return bool(_KEY_NAME.search(key)) or (bool(_SECRET_NAME.search(key)) and not _names_a_secret(text))


def redact(value: Any) -> Any:
    """The same value with the credentials in it replaced by HIDDEN, at any depth."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: HIDDEN if _holds_credential(k, v) else redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value
