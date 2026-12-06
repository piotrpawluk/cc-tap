"""Files with credentials that worker sessions may use but never show.

Peter keeps them under the state directory, in `secrets/`, as lines of `NAME=value`. A
session uses one by `source`-ing it in the command that needs the values. The guard refuses
every other way of touching these files, and the values are masked wherever cc-tap passes
text on: both are needed, because a parser cannot follow every way a shell can print.
"""

import json
import re
from pathlib import Path

from cc_tap.tail import state_path

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_MIN_VALUE = 6  # shorter values would mask ordinary words
_cache: dict = {"stamp": None, "pairs": []}


def secrets_dir() -> Path:
    return state_path("secrets")


def helpers_dir() -> Path:
    """Scripts Peter has put there for worker sessions to run (a tunnel, a log query)."""
    return state_path("bin")


def run_dir() -> Path:
    """Signed-in state (browser cookies and the like) that helper scripts leave for sessions."""
    return state_path("run")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def pairs() -> list[tuple[str, str]]:
    """(name, value) of every line in every secrets file; re-read when a file changes."""
    root = secrets_dir()
    try:
        files = sorted(p for p in root.iterdir() if p.is_file())
        stamp = (str(root), tuple((p.name, p.stat().st_mtime_ns) for p in files))
    except OSError:
        return []
    if _cache["stamp"] != stamp:
        found = []
        for path in files:
            try:
                lines = path.read_text(errors="ignore").splitlines()
            except OSError:
                continue
            for line in lines:
                match = _LINE_RE.match(line)
                if match:
                    found.append((match.group(1), _unquote(match.group(2))))
        _cache.update(stamp=stamp, pairs=found)
    return list(_cache["pairs"])


def names() -> list[str]:
    return [name for name, _ in pairs()]


_state_cache: dict = {"stamp": None, "values": []}
_MIN_STATE_VALUE = 16  # cookie and storage values shorter than this are flags, not tokens


_PLAIN_KEYS = {"name", "domain", "path", "origin", "url", "samesite", "localstorage", "key"}


def _values(node, found: set, key: str = "") -> None:
    """Collect the strings of a state file that can be tokens: long, and not a name or an address."""
    if isinstance(node, dict):
        for name, item in node.items():
            _values(item, found, str(name).lower())
    elif isinstance(node, list):
        for item in node:
            _values(item, found, key)
    elif isinstance(node, str) and len(node) >= _MIN_STATE_VALUE:
        address = node.startswith(("http://", "https://"))
        if key not in _PLAIN_KEYS and not address:
            found.add(node)


def state_values() -> list[str]:
    """Every long string in the JSON files of the run directory, bar names and addresses."""
    root = run_dir()
    try:
        files = sorted(p for p in root.iterdir() if p.suffix == ".json" and p.is_file())
        stamp = (str(root), tuple((p.name, p.stat().st_mtime_ns) for p in files))
    except OSError:
        return []
    if _state_cache["stamp"] != stamp:
        found: set = set()
        for path in files:
            try:
                _values(json.loads(path.read_text(errors="ignore")), found)
            except (OSError, ValueError):
                continue
        _state_cache.update(stamp=stamp, values=sorted(found, key=len, reverse=True))
    return list(_state_cache["values"])


def mask(text: str, placeholder: str) -> str:
    """Text with the value of every secret (not of a *_USER / *_URL / *_HOST line) replaced."""
    for value in state_values():
        if value in text:
            text = text.replace(value, placeholder)
    for name, value in sorted(pairs(), key=lambda pair: -len(pair[1])):
        public = name.upper().endswith(("_USER", "_USERNAME", "_URL", "_HOST", "_LOGIN"))
        if not public and len(value) >= _MIN_VALUE and value in text:
            text = text.replace(value, placeholder)
    return text
