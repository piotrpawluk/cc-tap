"""Linking an API session to its local Claude Code transcript.

The session API does not report the working directory or git branch of a local
(Remote Control) session. Claude Code's own transcript does: every line of
`~/.claude/projects/<encoded-dir>/<local-session-id>.jsonl` carries `cwd` and
`gitBranch`. Event IDs from the API appear in that file, so a session is linked to
its transcript by finding one of its event IDs there. Only IDs are searched for and
only `cwd`, `gitBranch` and `sessionId` are read; transcript content is not returned.
"""

import json
import os
import re
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

import requests

from cc_tap.tail import CursorStore, state_path

EDGE_BYTES = 2 * 1024 * 1024
INFO_TAIL_BYTES = 512 * 1024
FULL_SCAN_BUDGET_S = 20.0

# /tmp/claude-501/-Users-me-workspace-infra/<local-session-id>/tasks/…
_TASK_PATH_RE = re.compile(r"/claude-\d+/(-[^/\s\"\\]+)/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/")


def projects_dir() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return Path(config) / "projects"


class LinkStore(CursorStore):
    """Remembers, per session, the path of its local transcript."""

    def __init__(self, path: Path | None = None):
        super().__init__(path or state_path("links.json"))


def _transcripts(root: Path) -> list[Path]:
    """All transcript files, most recently modified first."""
    files = []
    for path in root.glob("*/*.jsonl"):
        try:
            files.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return [path for _, path in sorted(files, reverse=True)]


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _edges(path: Path) -> bytes:
    """The first and last EDGE_BYTES of a file."""
    with path.open("rb") as f:
        head = f.read(EDGE_BYTES)
        size = f.seek(0, os.SEEK_END)
        if size <= EDGE_BYTES:
            return head
        f.seek(max(EDGE_BYTES, size - EDGE_BYTES))
        return head + b"\n" + f.read()


def _contains(path: Path, needles: list[bytes]) -> bool:
    """Whether the whole file contains any needle, read in overlapping chunks."""
    overlap = max(len(n) for n in needles)
    carry = b""
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            data = carry + chunk
            if any(n in data for n in needles):
                return True
            carry = data[-overlap:]
    return False


def find_transcript(
    event_ids: Iterable[str],
    events_text: str = "",
    root: Path | None = None,
    budget_s: float = FULL_SCAN_BUDGET_S,
    clock: Callable[[], float] = time.monotonic,
    not_before: float = 0.0,
) -> tuple[Path | None, str]:
    """Locate the transcript of a session. Returns (path, how it was found).

    Tries, in order: a background-task path seen in the events (it names a transcript
    directly, and counts only if that file also holds one of the event IDs), the start
    and end of every transcript, then whole files within a time budget. Transcripts last
    modified before `not_before` (the session's creation time) cannot belong to it and
    are skipped. If nothing holds an event ID, a transcript named by a task path is
    returned as 'task_path_unverified': such a path can also come from another session's
    replayed history.
    """
    root = root or projects_dir()
    needles = [i.encode() for i in event_ids if i]
    unverified: Path | None = None
    for encoded, local_id in dict.fromkeys(_TASK_PATH_RE.findall(events_text)):
        candidate = root / encoded / f"{local_id}.jsonl"
        if not candidate.is_file():
            continue
        if needles and _contains(candidate, needles):
            return candidate, "task_path"
        unverified = unverified or candidate

    def fallback(reason: str) -> tuple[Path | None, str]:
        return (unverified, "task_path_unverified") if unverified else (None, reason)

    if not needles or not root.is_dir():
        return fallback("not_found")
    files = [p for p in _transcripts(root) if _mtime(p) >= not_before]
    for path in files:
        try:
            edges = _edges(path)
        except OSError:
            continue
        if any(n in edges for n in needles):
            return path, "event_id"

    deadline = clock() + budget_s
    for path in files:
        if clock() > deadline:
            return fallback("search_timed_out")
        try:
            if path.stat().st_size > 2 * EDGE_BYTES and _contains(path, needles):
                return path, "event_id_full_scan"
        except OSError:
            continue
    return fallback("not_found")


def read_local_info(transcript: Path) -> dict:
    """Working directory and branch from the most recent lines of a transcript."""
    info: dict = {"cwd": None, "branch": None, "worktree": None, "local_session_id": transcript.stem}
    try:
        with transcript.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - INFO_TAIL_BYTES))
            lines = f.read().splitlines()
        info["transcript_modified_at"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(transcript.stat().st_mtime)
        )
    except OSError:
        return info
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue  # first line of the chunk is usually cut in the middle
        if isinstance(entry, dict) and entry.get("cwd"):
            info["cwd"] = entry["cwd"]
            info["branch"] = entry.get("gitBranch") or None
            break
    # In a linked git worktree, .git is a file pointing at the main repository.
    if info["cwd"] and os.path.isfile(os.path.join(info["cwd"], ".git")):
        info["worktree"] = info["cwd"]
    return info


def local_info(
    client,
    session_id: str,
    links: LinkStore,
    cursors: CursorStore,
    root: Path | None = None,
    created_at: str = "",
) -> dict:
    """Local details of a session, linking it to its transcript on first use.

    Several API sessions can share one transcript: re-registering Remote Control for the
    same local session creates a new API session, so `local_session_id` is not unique.
    """
    saved = links.get(session_id)
    if saved and Path(saved).is_file():
        return {**read_local_info(Path(saved)), "transcript": saved, "linked_by": "saved"}

    first_page = client.get_events_page(session_id, {"limit": 50}).get("data", [])
    event_ids = [e.get("uuid", "") for e in first_page]
    event_ids.append(cursors.get(session_id))
    transcript, how = find_transcript(
        event_ids, json.dumps(first_page, default=str), root, not_before=_epoch(created_at)
    )
    if transcript is None:
        return {"cwd": None, "branch": None, "worktree": None, "transcript": None, "linked_by": how}
    if how != "task_path_unverified":
        links.set(session_id, str(transcript))
    return {**read_local_info(transcript), "transcript": str(transcript), "linked_by": how}


def _epoch(iso: str) -> float:
    """Seconds since the epoch for an ISO timestamp, or 0 if it cannot be parsed."""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


_UUID_FIELD_RE = re.compile(rb'"uuid":\s?"([0-9a-f-]{36})"')
NEGATIVE_PREFIX = "none:"
NEGATIVE_TTL_S = 24 * 3600
CHUNK_BYTES = 8 * 1024 * 1024


def _uuids_in(path: Path) -> set[bytes]:
    """Every value of a "uuid" field in a transcript."""
    found: set[bytes] = set()
    carry = b""
    with path.open("rb") as f:
        while chunk := f.read(CHUNK_BYTES):
            data = carry + chunk
            found.update(_UUID_FIELD_RE.findall(data))
            carry = data[-64:]
    return found


def link_many(
    client,
    sessions: list[dict],
    links: LinkStore,
    cursors: CursorStore,
    root: Path | None = None,
    api_budget_s: float = 15.0,
    scan_budget_s: float = 25.0,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, dict], int]:
    """Local details for many sessions at once: ({session id: details}, sessions still unresolved).

    Sessions with a saved link cost nothing. For the others one page of events is fetched
    each, then all transcripts are read once, newest first, looking for any of the collected
    event IDs. Both phases are time-boxed; what does not fit is left for the next call. A
    session whose events appear in no transcript is remembered as such for a day.
    """
    root = root or projects_dir()
    result: dict[str, dict] = {}
    todo: list[dict] = []
    for session in sessions:
        sid = session["id"]
        saved = links.get(sid)
        if saved and Path(saved).is_file():
            result[sid] = {**read_local_info(Path(saved)), "transcript": saved, "linked_by": "saved"}
        elif (
            saved.startswith(NEGATIVE_PREFIX)
            and time.time() - float(saved[len(NEGATIVE_PREFIX) :]) < NEGATIVE_TTL_S
        ):
            continue
        else:
            todo.append(session)
    if not todo:
        return result, 0

    owner: dict[bytes, str] = {}
    hinted: dict[Path, None] = {}
    fetched: list[dict] = []
    unreadable = 0
    deadline = clock() + api_budget_s
    for session in todo:
        if clock() > deadline:
            break
        try:
            page = client.get_events_page(session["id"], {"limit": 50}).get("data", [])
        except requests.HTTPError:
            # The API will not serve this session's events (typically an old session):
            # it cannot be linked, and asking again on every call would never finish.
            links.set(session["id"], f"{NEGATIVE_PREFIX}{time.time():.0f}")
            unreadable += 1
            continue
        fetched.append(session)
        for event_id in [e.get("uuid", "") for e in page] + [cursors.get(session["id"])]:
            if event_id:
                owner.setdefault(event_id.encode(), session["id"])
        for encoded, local_id in _TASK_PATH_RE.findall(json.dumps(page, default=str)):
            hinted[root / encoded / f"{local_id}.jsonl"] = None

    unresolved = {s["id"] for s in fetched}
    oldest = min((_epoch(s.get("created_at", "")) for s in fetched), default=0.0)
    files = [p for p in hinted if p.is_file()]
    files += (
        [p for p in _transcripts(root) if p not in hinted and _mtime(p) >= oldest] if root.is_dir() else []
    )
    deadline = clock() + scan_budget_s
    finished = True
    for path in files:
        if not unresolved:
            break
        if clock() > deadline:
            finished = False
            break
        try:
            matched = {owner[u] for u in _uuids_in(path) if u in owner} & unresolved
        except OSError:
            continue
        for sid in matched:
            links.set(sid, str(path))
            result[sid] = {**read_local_info(path), "transcript": str(path), "linked_by": "event_id"}
            unresolved.discard(sid)
    if finished:
        for sid in unresolved:
            links.set(sid, f"{NEGATIVE_PREFIX}{time.time():.0f}")
        unresolved = set()
    return result, len(todo) - len(fetched) - unreadable + len(unresolved)
