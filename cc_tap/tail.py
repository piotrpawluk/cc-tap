"""Reading the recent end of a session's event history.

The events endpoint returns events oldest first and offers no newest-first read:
`after_id` pages forward, `before_id` returns the page just before a known event.
Reaching the end of a long session therefore means walking forward once. To avoid
repeating that walk, the position reached is remembered per session in a local
file (event IDs only, never event content).
"""

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import requests

KEEP_EVENTS = 1000
SAVE_EVERY_PAGES = 10


def state_path(name: str) -> Path:
    """Path of a cc-tap state file (directory overridable with CC_TAP_STATE_DIR)."""
    state_dir = os.environ.get("CC_TAP_STATE_DIR") or os.path.expanduser("~/.cc-tap")
    return Path(state_dir) / name


def _key(session_id: str) -> str:
    return session_id.replace("session_", "").replace("cse_", "")


class CursorStore:
    """Remembers, per session, an event ID near the end of its history."""

    def __init__(self, path: Path | None = None):
        self.path = path or state_path("cursors.json")

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, session_id: str) -> str:
        return self._load().get(_key(session_id), "")

    def set(self, session_id: str, cursor: str) -> None:
        data = self._load()
        data[_key(session_id)] = cursor
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)


def extend_back(
    client,
    session_id: str,
    buffer: list[dict],
    anchor: str,
    enough: Callable[[list[dict]], bool],
    max_pages: int,
) -> tuple[list[dict], int]:
    """Prepend pages of older events, starting just before `anchor`, until `enough(buffer)`."""
    pages = 0
    while anchor and pages < max_pages and not enough(buffer):
        data = client.get_events_page(session_id, {"before_id": anchor}).get("data", [])
        if not data or data[0].get("uuid") == anchor:
            break
        buffer = data + buffer
        anchor = data[0].get("uuid")
        pages += 1
    return buffer, pages


def read_tail(
    client,
    store: CursorStore,
    session_id: str,
    want: Callable[[dict], bool] | None = None,
    n: int = 50,
    budget_s: float = 45.0,
    max_back_pages: int = 5,
    keep: int = KEEP_EVENTS,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[dict], dict]:
    """Return the most recent events of a session, oldest first, and how they were read.

    Walks forward from the remembered position to the end of the history, then pages
    backwards until `n` events satisfy `want` or `max_back_pages` is reached. If the
    forward walk does not finish within `budget_s`, progress is saved and `complete`
    is false: the events returned are then not the end of the session, and calling
    again continues from where this call stopped.
    """
    want = want or (lambda _event: True)
    deadline = clock() + budget_s
    start = store.get(session_id)
    cursor = start
    resumed = bool(start)
    buffer: list[dict] = []
    pages = walked = 0
    complete = False
    stopped = "budget"

    def save() -> None:
        # Remember the second-to-last event, so the next walk always returns at least one.
        if len(buffer) >= 2 and buffer[-2].get("uuid"):
            store.set(session_id, buffer[-2]["uuid"])

    while True:
        try:
            page = client.get_events_page(session_id, {"after_id": cursor} if cursor else None)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if resumed and pages == 0 and status in (400, 404):
                cursor, resumed = "", False  # remembered event no longer exists: start over
                continue
            raise
        pages += 1
        data = page.get("data", [])
        last = data[-1].get("uuid") if data else ""
        if data and last == cursor:
            stopped = "cursor_ignored"
            break
        walked += len(data)
        buffer = (buffer + data)[-keep:]
        if not data or not page.get("has_more") or not last:
            complete = True
            stopped = "end"
            break
        cursor = last
        if pages % SAVE_EVERY_PAGES == 0:
            save()
        if clock() > deadline:
            break
    save()

    enough = lambda events: sum(1 for e in events if want(e)) >= n  # noqa: E731
    anchor = buffer[0].get("uuid") if buffer else start
    buffer, back_pages = extend_back(client, session_id, buffer, anchor, enough, max_back_pages)

    info = {
        "complete": complete,
        "stopped": stopped,
        "resumed_from_saved_position": resumed,
        "forward_pages": pages,
        "forward_events": walked,
        "back_pages": back_pages,
        "newest_event_at": buffer[-1].get("created_at") if buffer else None,
    }
    return buffer, info
