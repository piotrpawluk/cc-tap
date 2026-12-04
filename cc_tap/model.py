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
BYPASS_MODES = ("bypassPermissions", "dontAsk")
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


def describe_action(
    tool: str, tool_input: dict | None, description: str = "", request_id: str | None = None
) -> dict:
    """The `pending` object for a tool waiting for the user's decision.

    The text leads with what will actually run (the command or the file), because the
    model's own description of an action can leave things out; the description follows.
    """
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool == "AskUserQuestion":
        questions = tool_input.get("questions") or [{}]
        first = questions[0] if isinstance(questions[0], dict) else {}
        return {
            "kind": "question",
            "text": str(first.get("question") or "")[:PREVIEW_CHARS],
            "request_id": request_id,
        }
    subject = tool_input.get("command") or tool_input.get("file_path") or tool_input.get("url")
    if not subject:
        rest = {k: v for k, v in tool_input.items() if k != "description"}
        subject = json.dumps(rest, default=str, ensure_ascii=False) if rest else ""
    note = description or tool_input.get("description") or ""
    text = f"{tool or '?'}: {subject}" if subject else f"{tool or '?'}"
    if note and note != subject:
        text = (
            f"{text[: PREVIEW_CHARS - 60]} — {note}" if len(text) > PREVIEW_CHARS - 60 else f"{text} — {note}"
        )
    return {"kind": "permission", "text": text[:PREVIEW_CHARS], "request_id": request_id}


def _state(raw: dict, field: str) -> str:
    """A status field in lower case without the enum prefix some API views put before it."""
    value = str(raw.get(field) or "").lower()
    for prefix in ("session_status_bucket_", "session_status_"):
        value = value.removeprefix(prefix)
    return value


def worker_alive(raw: dict) -> bool:
    """Whether a process is attached to the session and can take a message."""
    if _state(raw, "session_status") == "archived":
        return False
    return origin(raw) != "local" or raw.get("connection_status") == "connected"


def _turn_ended(raw: dict, observed: dict) -> float:
    ext = raw.get("external_metadata") or {}
    return max(
        epoch((ext.get("turn") or {}).get("ended_at", "")), epoch(observed.get("last_assistant_at") or "")
    )


def pending(raw: dict, observed: dict | None = None) -> dict | None:
    """What the session waits for, or None.

    A tool waiting for approval comes with the API's pending_action and is a permission
    request. A session that is merely marked as needing input asked in prose: that is a
    question, it has no request ID, and it is over once someone has written back.
    """
    observed = observed or {}
    ext = raw.get("external_metadata") or {}
    action = ext.get("pending_action")
    blocked = _state(raw, "status_bucket") == "blocked" or _state(raw, "session_status") == "requires_action"
    if not (action or blocked):
        return None
    if isinstance(action, dict):
        tool = (
            action.get("tool_name")
            or action.get("display_tool_name")
            or action.get("analytics_tool_name")
            or action.get("display_name")
            or ""
        )
        description = action.get("action_description") or action.get("description") or ""
        return describe_action(tool, action.get("input"), description, action.get("request_id"))
    answered_at = epoch(observed.get("last_user_at") or "")
    if answered_at and answered_at > _turn_ended(raw, observed):
        return None
    text = _summary(raw).get("needs_action") or str(action or "") or "The session is waiting for input."
    return {"kind": "question", "text": text[:PREVIEW_CHARS], "request_id": None}


def context_size(ext: dict) -> dict:
    """How full the session's context is: thousands of tokens and percent of its window."""
    usage = ext.get("context_usage")
    if not isinstance(usage, dict) or not isinstance(usage.get("used_tokens"), int):
        return {}
    if usage["used_tokens"] <= 0:  # not measured yet, as in a session that has just started
        return {}
    out = {"ctx": round(usage["used_tokens"] / 1000)}
    if isinstance(usage.get("max_tokens"), int) and usage["max_tokens"] > 0:
        out["ctx_pct"] = round(100 * usage["used_tokens"] / usage["max_tokens"])
    return out


def is_closed(raw: dict, closed: dict | None) -> bool:
    """Whether a session closed through cc-tap is still closed.

    The mark holds until the session does something again: resuming it is the owner's
    decision and reopens it.
    """
    if not isinstance(closed, dict) or not closed.get("at"):
        return False
    ext = raw.get("external_metadata") or {}
    acted = max(epoch(raw.get("updated_at", "")), epoch((ext.get("turn") or {}).get("ended_at", "")))
    return acted <= epoch(closed["at"]) + 5


def status(raw: dict, observed: dict | None = None, closed: dict | None = None) -> str:
    observed = observed or {}
    if _state(raw, "session_status") == "archived" or is_closed(raw, closed):
        return "archived"  # nothing can be sent until the session is resumed
    if not worker_alive(raw):
        return "offline"  # the local process is not attached
    # A message nobody picked up is newer than anything the session did: its process is gone,
    # whatever the session list still says.
    unanswered = epoch(observed.get("unanswered_send_at") or "")
    if unanswered and unanswered >= max(epoch(raw.get("updated_at", "")), _turn_ended(raw, observed)):
        return "offline"
    waiting = pending(raw, observed)
    if waiting:
        return f"waiting_{waiting['kind']}"
    if _state(raw, "status_bucket") == "failed":
        return "error"
    if _state(raw, "session_status") == "running" or _state(raw, "status_bucket") == "working":
        return "running"
    if observed.get("background_tasks"):
        return "running"  # between turns, but its background tasks will bring it back
    return "idle"


def build(raw: dict, local: dict | None, meta: dict | None) -> dict:
    """The session object returned by list_sessions, board and get_session.

    `meta` is what cc-tap stores for the session; its 'observed' entry holds facts read from
    the session's events (see control.observe), which the session list does not carry.
    """
    local = dict(local or {})
    meta = meta or {}
    observed = meta.get("observed") if isinstance(meta.get("observed"), dict) else {}
    # The branch a merge request was published from names the repository the session works in
    # more surely than where it happened to edit files.
    published = next(
        (r for r in local.get("repos") or [] if r.get("branch") == observed.get("published_branch")), None
    )
    if published and observed.get("published_branch"):
        local.update(
            repo=published["path"],
            branch=published["branch"],
            worktree=published["path"] if published.get("worktree") else None,
        )
    ext = raw.get("external_metadata") or {}
    summary = _summary(raw)
    artifacts = " ".join(str(a.get("title", "")) for a in ext.get("artifacts") or [] if isinstance(a, dict))
    activity = max(
        epoch(raw.get("updated_at", "")),
        epoch((ext.get("turn") or {}).get("ended_at", "")),
        epoch(local.get("transcript_modified_at", "")),
        epoch(observed.get("last_assistant_at") or ""),
    )
    preview = summary.get("recent_action") or summary.get("status_detail") or observed.get("preview") or ""
    if "jira_key" in meta:
        jira_key = meta["jira_key"]  # set, kept from an earlier sighting, or cleared on purpose
    else:
        jira_key = find_jira_key(
            local.get("branch"), raw.get("title"), summary.get("status_detail"), artifacts
        )
    mr_urls = list(
        dict.fromkeys([*(observed.get("mr_urls") or []), *([meta["mr_url"]] if meta.get("mr_url") else [])])
    )
    return {
        "sid": raw.get("id", ""),
        "title": raw.get("title") or "Untitled",
        "origin": origin(raw),
        "status": status(raw, observed, meta.get("closed")),
        "worker_alive": worker_alive(raw)
        and status(raw, observed, meta.get("closed")) not in ("offline", "archived"),
        "permission_mode": raw.get("permission_mode")
        or ext.get("permission_mode")
        or observed.get("permission_mode"),
        "cwd": local.get("cwd"),
        "repo": local.get("repo"),
        "branch": local.get("branch"),
        "worktree": local.get("worktree"),
        "repos": local.get("repos") or [],
        "created_at": raw.get("created_at"),
        "last_activity_at": _iso(activity) if activity else None,
        "last_assistant_at": observed.get("last_assistant_at"),
        "last_message_preview": preview[:PREVIEW_CHARS],
        **context_size(ext),
        "pending": pending(raw, observed),
        "meta": {
            "jira_key": jira_key,
            "stage": meta.get("stage"),
            "mr_url": meta.get("mr_url") or (mr_urls[-1] if mr_urls else None),
            "mr_urls": mr_urls,
            "started_by": meta.get("started_by"),
            "scratch": meta.get("scratch"),
            # What the session was started with; absent for sessions cc-tap did not start.
            **{k: meta[k] for k in ("model", "effort") if meta.get(k)},
        },
    }


def merge_observed(old: dict | None, new: dict) -> dict:
    """Earlier observations updated with newer ones; merge request links accumulate."""
    merged = {**(old or {}), **new}
    urls = [*((old or {}).get("mr_urls") or []), *(new.get("mr_urls") or [])]
    if urls:
        merged["mr_urls"] = list(dict.fromkeys(urls))
    return merged
