"""What a worker session's own hooks tell cc-tap: the end of a turn, a wait for approval.

The Stop hook fires when a turn ends and carries the final reply, so cc-tap learns the
outcome from one small file instead of reading the session's events. The file is named
after the local (transcript) ID, which is what the hook is given.
"""

import contextlib
import json
import time
from pathlib import Path

from cc_tap.redact import redact_text
from cc_tap.tail import state_path

# The report line is at the end of the reply, so that end is what is kept.
KEEP_CHARS = 8000


def turns_dir() -> Path:
    return state_path("turns")


def _path(local_id: str) -> Path | None:
    safe = "".join(c for c in local_id if c.isalnum() or c in "-_")
    return turns_dir() / f"{safe}.json" if safe else None


def _write(local_id: str, data: dict) -> None:
    path = _path(local_id)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def read(local_id: str) -> dict:
    path = _path(local_id)
    try:
        data = json.loads(path.read_text()) if path else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(payload: dict) -> None:
    """Store what a Stop or Notification hook call says. Never raises: a hook must not fail."""
    with contextlib.suppress(Exception):
        local_id = str(payload.get("session_id") or "")
        event = payload.get("hook_event_name")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if event == "Stop":
            text = redact_text(str(payload.get("last_assistant_message") or ""))[-KEEP_CHARS:]
            tasks = payload.get("background_tasks")
            _write(
                local_id,
                {
                    "at": now,
                    "prompt_id": str(payload.get("prompt_id") or ""),
                    "text": text,
                    "background_tasks": tasks if isinstance(tasks, list) else [],
                },
            )
        elif event == "Notification" and payload.get("notification_type") == "permission_prompt":
            data = read(local_id)
            data["waiting"] = {"at": now, "text": redact_text(str(payload.get("message") or ""))[:300]}
            _write(local_id, data)
