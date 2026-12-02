"""The session object cc-tap returns, built from the API, the local transcript and stored meta."""

import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from cc_tap.tail import CursorStore, state_path

STAGES = ("analysis", "spec_ready", "dev", "mr_open", "merged", "deployed_qa", "done")
STATUSES = ("running", "idle", "waiting_question", "waiting_permission", "error", "offline", "archived")
PREVIEW_CHARS = 200

_JIRA_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d+)\b")
# Things shaped like an issue key that are not one.
_NOT_JIRA = {
    "UTF",
    "SHA",
    "ISO",
    "GPT",
    "HTTP",
    "CVE",
    "RFC",
    "TLS",
    "AES",
    "MD",
    "UTC",
    "RS",
    "HS",
    "ES",
    "X",
}


class MetaStore(CursorStore):
    """Orchestration data per session (jira_key, stage, mr_url, started_by)."""

    def __init__(self, path: Path | None = None):
        super().__init__(path or state_path("meta.json"))

    def get(self, session_id: str) -> dict:
        value = super().get(session_id)
        return dict(value) if isinstance(value, dict) else {}


def audit(tool: str, sid: str, summary: str, result: str, path: Path | None = None) -> None:
    """Append one line to the audit log of state-changing calls."""
    path = path or state_path("audit.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": _iso(time.time()), "tool": tool, "sid": sid, "summary": summary[:200], "result": result}
    with path.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(value) -> float:
    """Seconds since the epoch from an ISO string or a millisecond number; 0 if unusable."""
    if isinstance(value, int | float):
        return value / 1000 if value > 1e11 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def origin(raw: dict) -> str:
    return "local" if raw.get("environment_kind") == "bridge" else "cloud"


def find_jira_key(*texts: str | None) -> str | None:
    allowed = {p.strip() for p in os.environ.get("CC_TAP_JIRA_PROJECTS", "").split(",") if p.strip()}
    for text in texts:
        for project, number in _JIRA_RE.findall(text or ""):
            if (allowed and project in allowed) or (not allowed and project not in _NOT_JIRA):
                return f"{project}-{number}"
    return None


def _summary(raw: dict) -> dict:
    summary = raw.get("post_turn_summary")
    if not isinstance(summary, dict):
        summary = (raw.get("external_metadata") or {}).get("post_turn_summary")
    return summary if isinstance(summary, dict) else {}


def pending(raw: dict) -> dict | None:
    """What the session waits for, or None. The API fields used here are not documented."""
    ext = raw.get("external_metadata") or {}
    action = ext.get("pending_action")
    blocked = raw.get("status_bucket") == "blocked" or raw.get("session_status") == "requires_action"
    if not (action or blocked):
        return None
    described = json.dumps(action, default=str) if isinstance(action, dict | list) else str(action or "")
    kind = "question" if "AskUserQuestion" in described or "question" in described.lower() else "permission"
    text = _summary(raw).get("needs_action") or described
    request_id = action.get("request_id") if isinstance(action, dict) else None
    return {"kind": kind, "text": text[:PREVIEW_CHARS], "request_id": request_id}


def status(raw: dict) -> str:
    is_local = origin(raw) == "local"
    archived = raw.get("session_status") == "archived"
    if is_local and (archived or raw.get("connection_status") != "connected"):
        return "offline"  # the local process is not running; nothing can be sent until it is started
    if archived:
        return "archived"
    waiting = pending(raw)
    if waiting:
        return f"waiting_{waiting['kind']}"
    if raw.get("status_bucket") == "failed":
        return "error"
    if raw.get("session_status") == "running" or raw.get("status_bucket") == "working":
        return "running"
    return "idle"


def build(raw: dict, local: dict | None, meta: dict | None) -> dict:
    """The session object returned by list_sessions, board and get_session."""
    local = local or {}
    meta = meta or {}
    ext = raw.get("external_metadata") or {}
    summary = _summary(raw)
    artifacts = " ".join(str(a.get("title", "")) for a in ext.get("artifacts") or [] if isinstance(a, dict))
    activity = max(
        epoch(raw.get("updated_at", "")),
        epoch((ext.get("turn") or {}).get("ended_at", "")),
        epoch(local.get("transcript_modified_at", "")),
    )
    preview = summary.get("recent_action") or summary.get("status_detail") or ""
    return {
        "sid": raw.get("id", ""),
        "title": raw.get("title") or "Untitled",
        "origin": origin(raw),
        "status": status(raw),
        "cwd": local.get("cwd"),
        "branch": local.get("branch"),
        "worktree": local.get("worktree"),
        "created_at": raw.get("created_at"),
        "last_activity_at": _iso(activity) if activity else None,
        "last_message_preview": preview[:PREVIEW_CHARS],
        "pending": pending(raw),
        "meta": {
            "jira_key": meta.get("jira_key")
            or find_jira_key(local.get("branch"), raw.get("title"), summary.get("status_detail"), artifacts),
            "stage": meta.get("stage"),
            "mr_url": meta.get("mr_url"),
            "started_by": meta.get("started_by"),
        },
    }
