"""Masking of secrets in text that leaves cc-tap.

Session transcripts contain whatever was typed or printed in the session. Before a
tool result is returned, recognisable secrets are replaced with a placeholder. This
is pattern matching: it catches known token formats and values labelled as keys,
tokens or passwords, not every possible credential written in free text.
"""

import re
from typing import Any

from cc_tap import secrets

MASK = "***REDACTED***"

_SECRET_NAME = r"(?:api[_-]?key|key|token|secret|password|passwd|pass|pwd|hasło|haslo|credentials?)"  # noqa: S105
_NAME_RE = re.compile(rf"(?i)^[\w.-]*{_SECRET_NAME}$")
_NOT_SECRET_VALUES = {"true", "false", "null", "none", "yes", "no"}
# Names that end in "key" but do not hold a secret.
_NOT_SECRET_NAMES = {
    "jira_key",
    "issue_key",
    "cache_key",
    "primary_key",
    "foreign_key",
    "partition_key",
    "sort_key",
    "idempotency_key",
    "public_key",
    "bypass",
}

_TOKEN_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bcshk_[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bgl(?:sa|pt|dt|rt|cbt|ptt|ft|imt|agent|oas)[-_][A-Za-z0-9_-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
]

# Authorization: Bearer <token> / Basic <token>
_AUTH_RE = re.compile(r"(?i)\b(bearer|basic)(\s+)[A-Za-z0-9._~+/-]{16,}=*")
# scheme://user:password@host
_URL_AUTH_RE = re.compile(r"(://[^\s/:@]+:)[^\s/@]+(@)")
# NAME=value, "name": "value", hasło: value — where the name ends in key/token/secret/password…
_ASSIGN_RE = re.compile(
    rf"(?i)(?<![\w.-])([\w.-]*{_SECRET_NAME})(\\?[\"']?\s*[:=]\s*\\?[\"']?)([^\s\"'\\,;]{{4,}})"
)
# login / password pairs written next to each other: user@example.com / Passw0rd
_EMAIL_PAIR_RE = re.compile(r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+)(\s*[/|:]\s*)([^\s/|:,;]{4,})")
# Free-text credentials: after a word such as "creds" or "hasło", password-looking words nearby.
_CREDS_HINT_RE = re.compile(r"(?i)\b(?:creds|credentials?|logins?|passwords?|has[łl][oa]|dane logowania)\b")
_CREDS_WINDOW = 600
_WORD_RE = re.compile(r"[^\s,;()\[\]{}<>\"']+")
# A line holding exactly "<login> / <password>", optionally after a "<label>:".
_PAIR_LINE_RE = re.compile(r"(?m)^([ \t]*(?:\S+:[ \t]+)?\S+[ \t]+/[ \t]+)(\S{4,})([ \t]*)$")
# Words that look random but are identifiers, not passwords.
_NOT_PASSWORD_RE = re.compile(
    r"(?i)^(?:"
    r"\d{4}-\d\d-\d\d(?:[T ][\d:.]+(?:Z|[+-]\d\d:?\d\d)?)?"  # date or timestamp
    r"|\d\d:\d\d(?::\d\d)?(?:\.\d+)?Z?"  # time
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # UUID
    r"|[0-9a-f]{7,64}"  # hash
    r"|[a-z]+_[A-Za-z0-9]+"  # prefixed ID: toolu_…, req_…, msg_…, session_…
    r"|v?\d+(?:\.\d+)+\S*"  # version
    r"|[A-Z]+-\d+"  # issue key
    r"|[\w.]+(?:-[\w.]+)+-[0-9a-f]{7,40}"  # image or build tag ending in a commit hash
    r")$"
)


def _looks_like_password(word: str) -> bool:
    word = word.strip("`*_~").rstrip(".:")  # Markdown emphasis and code marks are not part of it
    if not 6 <= len(word) <= 64 or MASK in word or _NOT_PASSWORD_RE.match(word):
        return False
    if any(c in word for c in "/\\=:"):  # paths, URLs, key=value, times
        return False
    has_lower = any(c.islower() for c in word)
    has_upper = any(c.isupper() for c in word)
    has_digit = any(c.isdigit() for c in word)
    has_symbol = any(not c.isalnum() and c not in "._-@" for c in word)
    return has_digit and (has_lower or has_upper) and ((has_lower and has_upper) or has_symbol)


def _mask_near_hints(text: str) -> str:
    hints = list(_CREDS_HINT_RE.finditer(text))
    if not hints:
        return text
    # A "<login> / <password>" line counts within a window after the hint (a heading such as
    # "creds:" is followed by several lines). A lone password-looking word counts only on the
    # hint's own line: further away, such words are commit hashes, tags and identifiers.
    spans = [(m.end(), m.end() + _CREDS_WINDOW) for m in hints]
    lines = []
    for m in hints:
        end = text.find("\n", m.end())
        lines.append((m.end(), len(text) if end == -1 else end))

    def near(position: int) -> bool:
        return any(start <= position < end for start, end in spans)

    def pair(match: re.Match) -> str:
        if not near(match.start()):
            return match.group(0)
        return f"{match.group(1)}{MASK}{match.group(3)}"

    def word(match: re.Match) -> str:
        on_hint_line = any(start <= match.start() < end for start, end in lines)
        return MASK if on_hint_line and _looks_like_password(match.group(0)) else match.group(0)

    return _WORD_RE.sub(word, _PAIR_LINE_RE.sub(pair, text))


def _assign(match: re.Match) -> str:
    if match.group(3).lower() in _NOT_SECRET_VALUES or match.group(1).lower() in _NOT_SECRET_NAMES:
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{MASK}"


def redact_text(text: str) -> str:
    """Return text with recognisable secrets masked, and every value kept in a secrets file."""
    text = secrets.mask(text, MASK)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(MASK, text)
    text = _AUTH_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _URL_AUTH_RE.sub(lambda m: f"{m.group(1)}{MASK}{m.group(2)}", text)
    text = _ASSIGN_RE.sub(_assign, text)
    text = _EMAIL_PAIR_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    return _mask_near_hints(text)


def redact(value: Any) -> Any:
    """Return a copy of a JSON-like value with secrets masked, including by field name."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            secret_name = (
                isinstance(key, str) and _NAME_RE.match(key) and key.lower() not in _NOT_SECRET_NAMES
            )
            if secret_name and isinstance(item, str | int | float) and item:
                out[key] = MASK
            else:
                out[key] = redact(item)
        return out
    return value
