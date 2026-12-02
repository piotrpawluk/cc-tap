"""Masking of secrets in text that leaves cc-tap.

Session transcripts contain whatever was typed or printed in the session. Before a
tool result is returned, recognisable secrets are replaced with a placeholder. This
is pattern matching: it catches known token formats and values labelled as keys,
tokens or passwords, not every possible credential written in free text.
"""

import re
from typing import Any

MASK = "***REDACTED***"

_SECRET_NAME = r"(?:api[_-]?key|key|token|secret|password|passwd|pass|pwd|hasło|haslo|credentials?)"  # noqa: S105
_NAME_RE = re.compile(rf"(?i)^[\w.-]*{_SECRET_NAME}$")
_NOT_SECRET_VALUES = {"true", "false", "null", "none", "yes", "no"}

_TOKEN_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}"),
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
_CREDS_WINDOW = 300
_WORD_RE = re.compile(r"[^\s,;()\[\]{}<>\"']+")


def _looks_like_password(word: str) -> bool:
    word = word.rstrip(".:")
    if not 6 <= len(word) <= 64 or "/" in word or "\\" in word or MASK in word:
        return False
    has_lower = any(c.islower() for c in word)
    has_upper = any(c.isupper() for c in word)
    has_digit = any(c.isdigit() for c in word)
    has_symbol = any(not c.isalnum() and c not in "._-@" for c in word)
    return has_digit and (has_lower or has_upper) and ((has_lower and has_upper) or has_symbol)


def _mask_near_hints(text: str) -> str:
    spans = [(m.end(), m.end() + _CREDS_WINDOW) for m in _CREDS_HINT_RE.finditer(text)]
    if not spans:
        return text

    def replace(match: re.Match) -> str:
        near = any(start <= match.start() < end for start, end in spans)
        return MASK if near and _looks_like_password(match.group(0)) else match.group(0)

    return _WORD_RE.sub(replace, text)


def _assign(match: re.Match) -> str:
    if match.group(3).lower() in _NOT_SECRET_VALUES:
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{MASK}"


def redact_text(text: str) -> str:
    """Return text with recognisable secrets masked."""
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
            if isinstance(key, str) and _NAME_RE.match(key) and isinstance(item, str | int | float) and item:
                out[key] = MASK
            else:
                out[key] = redact(item)
        return out
    return value
