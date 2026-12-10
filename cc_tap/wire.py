"""The shape of tool results as they go to the orchestrator.

The tools build full, regular objects. Their reader is a model that pays for every
character, so this layer shortens them on the way out without losing facts: session IDs
become short handles, empty and default fields go, paths and times lose what never varies,
and lists of like objects become one table.
"""

import json
import os
import re
from pathlib import Path

from cc_tap.tail import state_path

_HANDLE_RE = re.compile(r"^s\d+$")
_JIRA_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")
_TIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d)(?::\d\d(?:\.\d+)?)?(?:Z|\+00:00)$")

# Columns of the session table, and where each comes from in a session object.
SESSION_COLUMNS = {
    "id": lambda s: s.get("id"),
    "status": lambda s: s.get("status"),
    "jira": lambda s: (s.get("meta") or {}).get("jira_key"),
    "stage": lambda s: (s.get("meta") or {}).get("stage"),
    "title": lambda s: s.get("title"),
    "repo": lambda s: s.get("repo"),
    "branch": lambda s: s.get("branch"),
    "last": lambda s: s.get("last_activity_at"),
    "pending": lambda s: (s.get("pending") or {}).get("text"),
    "cwd": lambda s: s.get("cwd"),
    "worktree": lambda s: s.get("worktree"),
    "mode": lambda s: s.get("permission_mode"),
    "created": lambda s: s.get("created_at"),
    "last_assistant": lambda s: s.get("last_assistant_at"),
    "preview": lambda s: s.get("last_message_preview"),
    "mr": lambda s: (s.get("meta") or {}).get("mr_url"),
    "alive": lambda s: s.get("worker_alive"),
    "ctx": lambda s: s.get("ctx"),
    "ctx_pct": lambda s: s.get("ctx_pct"),
    "cold": lambda s: s.get("cold"),
    "model": lambda s: (s.get("meta") or {}).get("model"),
    "effort": lambda s: (s.get("meta") or {}).get("effort"),
    "account": lambda s: s.get("account"),
}
DEFAULT_SESSION_COLUMNS = (
    "id",
    "status",
    "jira",
    "stage",
    "title",
    "repo",
    "branch",
    "last",
    "pending",
    "ctx",
    "cold",
    "account",
)


def is_handle(value: str) -> bool:
    return bool(_HANDLE_RE.match(value))


def is_jira_key(value: str) -> bool:
    return bool(_JIRA_RE.match(value))


class HandleStore:
    """Short, stable names for sessions: s1, s2, ... A handle is never given out twice."""

    def __init__(self, path: Path | None = None):
        self.path = path or state_path("handles.json")

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("by_sid"), dict):
            data = {"next": 1, "by_sid": {}}
        return data

    def handle(self, sid: str) -> str:
        """The handle of a session, made on first use."""
        data = self._load()
        if sid in data["by_sid"]:
            return data["by_sid"][sid]
        made = f"s{int(data.get('next') or 1)}"
        data["by_sid"][sid] = made
        data["next"] = int(made[1:]) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.path)
        return made

    def sid(self, handle: str) -> str:
        """The session a handle stands for, or ''."""
        for sid, known in self._load()["by_sid"].items():
            if known == handle:
                return sid
        return ""


def _short_path(path: str, home: str) -> str:
    if home and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home) :]
    return path


def _relative(path, base):
    """`path` as seen from `base` when it lies at or under it; otherwise unchanged."""
    if not isinstance(path, str) or not isinstance(base, str) or not base:
        return path
    if path == base:
        return "."
    if path.startswith(base.rstrip("/") + "/"):
        return "./" + path[len(base.rstrip("/")) + 1 :]
    return path


def _empty(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _is_session(value: dict) -> bool:
    return "sid" in value and "status" in value and "meta" in value


def _session(session: dict, full: bool) -> dict:
    """Drop what a session object says by default and what it says twice."""
    out = dict(session)
    if out.get("origin") == "local":
        out.pop("origin")
    if out.get("permission_mode") == "default":
        out.pop("permission_mode")
    # worker_alive is only news when it contradicts the status.
    if out.get("worker_alive") == (out.get("status") not in ("offline", "archived")):
        out.pop("worker_alive", None)
    repo = out.get("repo")
    repos = out.get("repos") or []
    if len(repos) <= 1 and all(r.get("repo") in (None, repo) or r.get("path") == repo for r in repos):
        out.pop("repos", None)
    for key in ("cwd", "worktree"):
        out[key] = _relative(out.get(key), repo)
    if out.get("worktree") == ".":
        out.pop("worktree")
    if out.get("cwd") == ".":
        out.pop("cwd")
    meta = dict(out.get("meta") or {})
    if meta.get("mr_urls") in ([], [meta.get("mr_url")]):
        meta.pop("mr_urls", None)
    if not full:
        meta.pop("scratch", None)
    out["meta"] = meta
    return out


def compact(value, handle, home: str | None = None, full: bool = False, _top: bool = True):
    """Shorten a tool result for a reading model. `handle` maps a session ID to its handle.

    With `full`, session objects keep their long ID beside the handle and their scratch
    directory: that is the one place where the orchestrator can look them up.
    """
    home = os.path.expanduser("~") if home is None else home
    if isinstance(value, dict):
        if _is_session(value):
            value = _session(value, full)
        out = {}
        for key, item in value.items():
            if key == "sid":
                if isinstance(item, str) and item:
                    out["id"] = handle(item)
                    if full:
                        out["sid"] = item
                continue
            if key == "others" and isinstance(item, dict):
                item = {handle(k) if str(k).startswith("session_") else k: v for k, v in item.items()}
            item = compact(item, handle, home, full, _top=False)
            # An empty list at the top level is an answer ("no sessions"); deeper it is noise.
            if _empty(item) and not (_top and isinstance(item, list)):
                continue
            out[key] = item
        return out
    if isinstance(value, list):
        return [compact(item, handle, home, full, _top=False) for item in value]
    if isinstance(value, str):
        timed = _TIME_RE.match(value)
        if timed:
            return timed.group(1) + "Z"
        return _short_path(value, home)
    return value


def table(objects: list[dict], columns: dict, wanted) -> dict:
    """Like objects as {cols, rows}: the keys are written once, not once per object."""
    cols = [c for c in wanted if c in columns]
    rows = [[columns[c](o) for c in cols] for o in objects]
    # A column nobody fills is not worth its header.
    keep = [i for i in range(len(cols)) if not rows or any(not _empty(r[i]) for r in rows)]
    return {"cols": [cols[i] for i in keep], "rows": [[r[i] for i in keep] for r in rows]}
