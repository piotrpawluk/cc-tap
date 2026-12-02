"""MCP server exposing Claude Code session tools."""

import argparse
import asyncio
import functools
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import requests as req_lib
from mcp.server.fastmcp import FastMCP

from cc_tap import control, model
from cc_tap.auth import load_oauth_token, load_org_uuid
from cc_tap.client import CCRClient, extract_text
from cc_tap.local import LinkStore, link_many, local_info, read_local_info
from cc_tap.redact import redact, redact_text
from cc_tap.tail import CursorStore, extend_back, read_tail

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "cc-tap",
    instructions=(
        "Bridge to Claude Code sessions — list, read, and interact with active sessions. "
        "Recognisable secrets in results are masked as ***REDACTED***."
    ),
)

_client: CCRClient | None = None
_client_lock = threading.Lock()


def _build_client() -> CCRClient:
    token_data = load_oauth_token()
    if not token_data:
        msg = "No Claude Code credentials found. Run 'claude /login' first."
        raise RuntimeError(msg)
    access_token = token_data["accessToken"]
    org_uuid = load_org_uuid(access_token)
    if not org_uuid:
        msg = "Could not determine organization UUID."
        raise RuntimeError(msg)
    return CCRClient(access_token=access_token, org_uuid=org_uuid)


def _get_client() -> CCRClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = _build_client()
    return _client


def _reset_client() -> None:
    """Clear cached client so next call re-reads credentials."""
    global _client
    with _client_lock:
        _client = None


def _with_retry(fn):
    """Call fn(client). On 401, refresh credentials and retry once."""
    client = _get_client()
    try:
        return fn(client)
    except req_lib.HTTPError as e:
        if e.response is not None and e.response.status_code == 401:
            logger.info("Got 401, refreshing credentials")
            _reset_client()
            client = _get_client()
            return fn(client)
        raise


def _dumps(value, **_ignored) -> str:
    """Serialise a tool result as JSON with secrets masked."""
    return json.dumps(redact(value), indent=2, default=str)


def _render(event: dict) -> str | None:
    """One line of conversation for an event, or None if it has nothing to show.

    Secrets are masked in the message text only, never in the label cc-tap adds.
    """
    ts = event.get("created_at", "")
    kind = event.get("type")
    if kind == "user":
        text = extract_text(event.get("message", {}).get("content", ""))
        if text.strip().startswith("[Request interrupted"):
            return f"[INTERRUPTED {ts}] the turn was interrupted (by the user or by interrupt_session)"
        return f"[USER {ts}] {redact_text(text)}" if text.strip() else None
    if kind == "assistant":
        text = extract_text(event.get("message", {}).get("content", []))
        return f"[ASSISTANT {ts}] {redact_text(text)}" if text.strip() else None
    if kind == "result":
        cost = event.get("total_cost_usd", 0) or 0
        usage = event.get("usage") or {}
        tokens_in = usage.get("input_tokens", 0) or 0
        tokens_out = usage.get("output_tokens", 0) or 0
        if not (event.get("is_error") or cost or tokens_in or tokens_out):
            return None
        error = " ERROR" if event.get("is_error") else ""
        return f"[RESULT{error} {ts}] cost=${cost:.4f} in={tokens_in} out={tokens_out}"
    return None


BULKY_CHARS = 1500


def _compact_event(event: dict) -> dict:
    """An event without payloads that are large and say nothing about the conversation."""
    out = dict(event)
    if out.get("type") == "control_response":
        response = dict(out.get("response") or {})
        answer = response.get("response")
        # A permission answer (behavior allow/deny) is small and matters; client query answers do not.
        if not (isinstance(answer, dict) and "behavior" in answer):
            size = len(json.dumps(answer, default=str))
            if size > BULKY_CHARS:
                response["response"] = f"<omitted {size} chars>"
                out["response"] = response
    for key, value in list(out.items()):
        if isinstance(value, list) and len(json.dumps(value, default=str)) > BULKY_CHARS:
            out[key] = f"<omitted list of {len(value)} items>"
    return out


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
BEFORE_TIME_MAX_PAGES = 40
BEFORE_ID_MAX_PAGES = 5


ROLES = ("user", "assistant", "tool", "interrupted", "error")
DEFAULT_ROLES = ("user", "assistant", "interrupted", "error")
SINCE_MAX_PAGES = 5
ENTRY_OVERHEAD = 90


def _entry(event: dict, include_tool_output: bool = False, outcomes: dict | None = None) -> dict | None:
    """An event as {event_id, role, text, ts}, or None if it carries nothing of the conversation.

    One event gives one entry. Tool calls are a single line naming the tool and what it ran;
    tool results are left out unless asked for, and then cut to their first line.
    """
    kind = event.get("type")
    content = (event.get("message") or {}).get("content", "")
    blocks = content if isinstance(content, list) else []
    role, text = None, ""
    outcome = None
    if kind == "user":
        text = extract_text(content).strip()
        if text.startswith("[Request interrupted"):
            role, text = "interrupted", "the turn was interrupted (by the user or by interrupt_session)"
        elif text:
            role = "user"
        elif include_tool_output:
            lines = []
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    inner = block.get("content", "")
                    raw = inner if isinstance(inner, str) else extract_text(inner)
                    first = raw.strip().splitlines()[0] if raw.strip() else ""
                    lines.append(f"result: {first[:200]}")
            role, text = ("tool", "\n".join(lines)) if lines else (None, "")
    elif kind == "assistant" and not event.get("parent_tool_use_id"):
        text = extract_text(content).strip()
        if text:
            role = "assistant"
        else:
            uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
            calls = [model.describe_action(str(b.get("name") or "?"), b.get("input"))["text"] for b in uses]
            role, text = ("tool", "\n".join(calls)) if calls else (None, "")
            # The worst outcome of the calls in this event; absent if their results were not read.
            found = {(outcomes or {}).get(str(b.get("id"))) for b in uses}
            outcome = next((o for o in ("blocked", "denied", "error", "ok") if o in found), None)
    elif kind == "result" and event.get("is_error"):
        role, text = (
            "error",
            str(event.get("result") or event.get("subtype") or "the turn ended with an error"),
        )
    if role is None:
        return None
    made = {
        "event_id": event.get("uuid"),
        "role": role,
        "text": redact_text(text),
        "ts": event.get("created_at"),
    }
    if outcome:
        made["outcome"] = outcome
    return made


def _fit_entries(entries: list[dict], max_chars: int, keep: str) -> tuple[list[dict], int]:
    """Entries whose texts fit in max_chars, keeping the newest ('newest') or the oldest ('oldest').

    At least one entry is returned; if it alone is too long its text is cut and marked.
    """
    ordered = list(reversed(entries)) if keep == "newest" else list(entries)
    kept: list[dict] = []
    used = 0
    for entry in ordered:
        size = len(entry["text"]) + ENTRY_OVERHEAD
        if kept and used + size > max_chars:
            break
        if not kept and size > max_chars:
            room = max(max_chars - ENTRY_OVERHEAD, 0)
            entry = {**entry, "text": entry["text"][:room], "cut": True}
        kept.append(entry)
        used += size
    if keep == "newest":
        kept.reverse()
    return kept, len(entries) - len(kept)


def _since(session_id: str, since_event_id: str, wanted, n: int) -> tuple[list[dict], bool]:
    """Events after an event, oldest first, and whether more may follow those returned."""
    events: list[dict] = []
    cursor = since_event_id
    more = True
    pages = 0
    while more and pages < SINCE_MAX_PAGES and sum(1 for e in events if wanted(e)) <= n:
        page = _with_retry(lambda c, cur=cursor: c.get_events_page(session_id, {"after_id": cur}))
        data = page.get("data", [])
        pages += 1
        if not data or data[-1].get("uuid") == cursor:
            more = False
            break
        events.extend(data)
        cursor = data[-1].get("uuid")
        more = bool(page.get("has_more"))
    return events, more


def _conversation(session_id: str, n: int, before: str, shown=None) -> tuple[list[dict], dict]:
    """The n most recent events with something to show, optionally only those before a point.

    `before` is an event ID (cheap: read directly) or an ISO date/time (the history is
    walked backwards from its end until that time is reached).
    """
    shown = shown or (lambda e: _render(e) is not None)
    if _UUID_RE.match(before):
        enough = lambda events: sum(1 for e in events if shown(e)) >= n  # noqa: E731
        events, pages = _with_retry(
            lambda c: extend_back(c, session_id, [], before, enough, BEFORE_ID_MAX_PAGES)
        )
        info = {"complete": True, "back_pages": pages, "newest_event_at": None, "reached_before": True}
    else:
        events, info = _tail(session_id, want=shown, n=n)
        info["reached_before"] = True
        if before:
            older = lambda e: (e.get("created_at") or "") < before  # noqa: E731
            enough = lambda events: sum(1 for e in events if shown(e) and older(e)) >= n  # noqa: E731
            anchor = events[0].get("uuid") if events else ""
            events, pages = _with_retry(
                lambda c: extend_back(c, session_id, events, anchor, enough, BEFORE_TIME_MAX_PAGES)
            )
            info["back_pages"] = info.get("back_pages", 0) + pages
            info["reached_before"] = bool(events) and older(events[0])
            events = [e for e in events if older(e)]
    info["last_event_id"] = events[-1].get("uuid") if events else None
    info["window"] = events
    return [e for e in events if shown(e)][-n:], info


SEPARATOR = "\n\n"
MIN_CUT_CHARS = 200


def _fit(lines: list[str], max_chars: int) -> tuple[list[str], int]:
    """Keep the newest lines whose joined length stays within max_chars.

    The oldest kept line is cut short when at least MIN_CUT_CHARS of it fit; the newest
    line is always returned, cut if necessary, so a result is never empty.
    """
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        room = max_chars - used - (len(SEPARATOR) if kept else 0)
        if len(line) <= room:
            kept.append(line)
            used += len(line) + (len(SEPARATOR) if len(kept) > 1 else 0)
            continue
        if room >= MIN_CUT_CHARS or not kept:
            suffix = f"… [message cut, {len(line)} chars in total]"
            kept.append(line[: max(room - len(suffix), 0)] + suffix)
        break
    kept.reverse()
    return kept, len(lines) - len(kept)


def _tail(session_id: str, want=None, n: int = 50) -> tuple[list[dict], dict]:
    """Most recent events of a session (oldest first) and how they were read."""
    return _with_retry(lambda c: read_tail(c, CursorStore(), session_id, want=want, n=n))


def _incomplete_note(info: dict) -> str:
    return (
        f"history is INCOMPLETE: still catching up with a long session (read {info['forward_events']} "
        f"events this call, newest from {info['newest_event_at']}). Later events exist but are not shown. "
        "Progress is saved; call again to continue."
    )


def _resolve_sid(sid: str, session_id: str) -> str:
    """Return the session ID from either parameter name.

    `sid` is the preferred name. `session_id` is kept for older callers, but some
    transports drop an argument with that name before it reaches the server.
    """
    value = (sid or session_id or "").strip()
    if not value:
        msg = "Missing session ID: pass it as 'sid' (the 'session_id' argument did not arrive or was empty)."
        raise ValueError(msg)
    return value


def _slim(session: dict) -> dict:
    """Drop bulky or sensitive parts of a raw session object."""
    out = dict(session)
    ctx = dict(out.get("session_context") or {})
    for key in ("mcp_config", "environment_variables"):
        if key in ctx:
            ctx[key] = "<omitted>"
    if ctx:
        out["session_context"] = ctx
    if out.get("session_url"):
        out["session_url"] = "<omitted>"  # carries an access token for the session
    ext = dict(out.get("external_metadata") or {})
    for key in ("permission_mode_device_proof", "turn_handoff", "post_turn_summary"):
        if key in ext:
            ext[key] = "<omitted>"
    if ext:
        out["external_metadata"] = ext
    return out


def _matches_query(session: dict, query: str) -> bool:
    if not query:
        return True
    q = query.lower()
    return q in session.get("id", "").lower() or q in (session.get("title") or "").lower()


def _matches_status(status: str, status_filter: str) -> bool:
    if status_filter == "active":
        return status != "archived"
    return not status_filter or status == status_filter


DEFAULT_RECENT_DAYS = 14


class ToolError(Exception):
    """An error with the fixed shape {code, message, hint}."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _error(code: str, message: str, hint: str = "") -> str:
    return _dumps({"error": {"code": code, "message": message, "hint": hint}})


def _errors(fn, audit_as: str = ""):
    """Turn failures of a tool into the fixed error shape instead of an exception.

    With `audit_as`, a refused or failed call is also written to the audit log, with the
    tool's first argument (the sid, or the cwd for start_session) as its subject.
    """

    def refused(args, code: str, message: str, hint: str = "") -> str:
        if audit_as:
            subject = str(args[0]) if args else ""
            content = (
                control.digest(str(args[1])) if len(args) > 1 and audit_as != "interrupt_session" else ""
            )
            if audit_as == "start_session":
                model.audit(audit_as, "", f"{subject} prompt {content}".strip(), f"refused: {code}")
            else:
                model.audit(audit_as, subject, content, f"refused: {code}")
        return _error(code, message, hint)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            return refused(args, e.code, e.message, e.hint)
        except ValueError as e:
            return refused(args, "invalid_argument", str(e))
        except req_lib.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 400:
                return refused(
                    args,
                    "invalid_argument",
                    "The session API rejected the request (HTTP 400).",
                    "The sid is probably malformed; copy it from list_sessions. Retrying will not help.",
                )
            if status == 404:
                return refused(args, "not_found", "No such session.", "Check the sid with list_sessions.")
            return refused(
                args,
                "bridge_error",
                f"Session API answered HTTP {status}.",
                "Try again; if it persists, the API changed.",
            )
        except (req_lib.RequestException, RuntimeError) as e:
            return refused(
                args, "bridge_error", str(e), "Check the network and 'claude /login' on this machine."
            )

    return wrapper


def _raw_sessions() -> list[dict]:
    return _with_retry(lambda c: c.list_sessions_raw()).get("data", [])


def _session_objects(origin: str, updated_after: str) -> tuple[list[dict], int]:
    """Session objects, newest activity first, and how many local ones still await linking."""
    raws = [r for r in _raw_sessions() if origin == "all" or model.origin(r) == origin]
    if updated_after:
        try:
            cutoff = (
                datetime.fromisoformat(updated_after.replace("Z", "+00:00")).replace(tzinfo=UTC).timestamp()
            )
        except ValueError:
            raise ValueError(f"updated_after is not an ISO date or time: {updated_after!r}") from None
    else:
        cutoff = time.time() - DEFAULT_RECENT_DAYS * 86400

    local_raws = [r for r in raws if model.origin(r) == "local"]
    local, unlinked = _with_retry(lambda c: link_many(c, local_raws, LinkStore(), CursorStore()))
    # A transcript shared by several API sessions says nothing about when each was last active.
    uses = Counter(info.get("transcript") for info in local.values())
    for info in local.values():
        if uses[info.get("transcript")] > 1:
            info.pop("transcript_modified_at", None)
    meta = model.MetaStore()
    sessions = [model.build(r, local.get(r["id"]), meta.get(r["id"])) for r in raws]
    sessions = [s for s in sessions if model.epoch(s["last_activity_at"] or "") >= cutoff]
    sessions.sort(key=lambda s: s["last_activity_at"] or "", reverse=True)
    return sessions, unlinked


def _under(cwd: str | None, prefix: str) -> bool:
    if not prefix:
        return True
    prefix = os.path.abspath(os.path.expanduser(prefix))
    return bool(cwd) and (cwd == prefix or cwd.startswith(prefix.rstrip("/") + "/"))


@mcp.tool()
@_errors
def list_sessions(
    status: list[str] | None = None,
    cwd_prefix: str = "",
    jira_key: str = "",
    query: str = "",
    updated_after: str = "",
    origin: str = "local",
    limit: int = 50,
    cursor: str = "",
) -> str:
    """List Claude Code sessions as JSON objects with cwd, branch, status and Jira key.

    By default only local (Remote Control) sessions active in the last 14 days are listed.
    A local session whose process is not running has status 'offline'.

    Args:
        status: Keep only these statuses: running, idle, waiting_question, waiting_permission,
            error, offline, archived.
        cwd_prefix: Keep only sessions whose working directory is this directory or below it.
        jira_key: Keep only sessions for this issue key (e.g. 'PC-866').
        query: Keep only sessions whose title or sid contains this text (case-insensitive).
        updated_after: ISO date or time; replaces the default 14-day window ('1970-01-01' for all).
        origin: 'local' (default), 'cloud' or 'all'.
        limit: Page size (default 50).
        cursor: 'next_cursor' of the previous page.
    """
    if origin not in ("local", "cloud", "all"):
        raise ValueError("origin must be 'local', 'cloud' or 'all'")
    unknown = set(status or []) - set(model.STATUSES)
    if unknown:
        raise ValueError(f"unknown status: {sorted(unknown)}; allowed: {list(model.STATUSES)}")
    sessions, unlinked = _session_objects(origin, updated_after)
    q = query.lower()
    sessions = [
        s
        for s in sessions
        if (not status or s["status"] in status)
        and _under(s["cwd"], cwd_prefix)
        and (not jira_key or s["meta"]["jira_key"] == jira_key)
        and (not q or q in s["title"].lower() or q in s["sid"].lower())
    ]
    start = int(cursor) if cursor.isdigit() else 0
    page = sessions[start : start + max(limit, 1)]
    more = start + len(page) < len(sessions)
    out = {"sessions": page, "next_cursor": str(start + len(page)) if more else None, "total": len(sessions)}
    if unlinked:
        out["linking_pending"] = unlinked
        out["note"] = (
            f"{unlinked} local session(s) not yet matched to a transcript (cwd unknown); call again."
        )
    return _dumps(out)


@mcp.tool()
@_errors
def board(cwd_prefix: str = "", updated_after: str = "") -> str:
    """Compact daily overview: one row per session, grouped by Jira key.

    Args:
        cwd_prefix: Keep only sessions whose working directory is this directory or below it.
        updated_after: ISO date or time; replaces the default 14-day window.
    """
    sessions, unlinked = _session_objects("local", updated_after)
    rows = []
    for s in sessions:
        if not _under(s["cwd"], cwd_prefix):
            continue
        row = {
            "jira_key": s["meta"]["jira_key"],
            "stage": s["meta"]["stage"],
            "status": s["status"],
            "title": s["title"][:40],
            "sid": s["sid"],
        }
        if s["pending"]:
            row["pending"] = s["pending"]["text"][:80]
        if s["meta"]["mr_url"]:
            row["mr_url"] = s["meta"]["mr_url"]
        rows.append(row)
    rows.sort(key=lambda r: (r["jira_key"] is None, r["jira_key"] or ""))
    out: dict = {"rows": rows}
    if unlinked:
        out["linking_pending"] = unlinked
    return json.dumps(redact(out), separators=(",", ":"), default=str)


@mcp.tool()
@_errors
def get_session(sid: str) -> str:
    """Full details of one session: the session object plus model, token usage and local transcript.

    Args:
        sid: The session ID (with or without 'session_' prefix).
    """
    sid = _resolve_sid(sid, "")
    raw = _with_retry(lambda c: c.get_session(sid))
    local = None
    if model.origin(raw) == "local":
        created_at = raw.get("created_at", "")
        full_id = raw.get("id", sid)
        local = _with_retry(
            lambda c: local_info(c, full_id, LinkStore(), CursorStore(), created_at=created_at)
        )
    ext = raw.get("external_metadata") or {}
    out = model.build(raw, local, model.MetaStore().get(raw.get("id", sid)))
    out["model"] = ext.get("last_served_model") or ext.get("model") or raw.get("configured_model")
    out["usage"] = ext.get("usage")
    out["context_usage"] = ext.get("context_usage")
    out["api"] = {
        k: raw.get(k)
        for k in ("session_status", "status_bucket", "connection_status", "updated_at", "environment_kind")
    }
    if local:
        out["local"] = {
            k: local.get(k) for k in ("transcript", "local_session_id", "transcript_modified_at", "linked_by")
        }
    return _dumps(out)


@mcp.tool()
@_errors
def set_meta(sid: str, jira_key: str = "", stage: str = "", mr_url: str = "") -> str:
    """Set orchestration data of a session. Only the fields given are changed; '-' clears a field.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        jira_key: Issue key, e.g. 'PC-866'.
        stage: One of analysis, spec_ready, dev, mr_open, merged, deployed_qa, done.
        mr_url: URL of the merge request.
    """
    sid = _resolve_sid(sid, "")
    if stage and stage != "-" and stage not in model.STAGES:
        raise ValueError(f"unknown stage {stage!r}; allowed: {list(model.STAGES)}")
    raw = _with_retry(lambda c: c.get_session(sid))
    store = model.MetaStore()
    meta = store.get(raw["id"])
    changes = {k: v for k, v in (("jira_key", jira_key), ("stage", stage), ("mr_url", mr_url)) if v}
    for key, value in changes.items():
        if value == "-":
            meta.pop(key, None)
        else:
            meta[key] = value
    store.set(raw["id"], meta)
    model.audit("set_meta", raw["id"], json.dumps(changes, ensure_ascii=False), "ok")
    local = model.origin(raw) == "local" and LinkStore().get(raw["id"])
    info = {**read_local_info(Path(local)), "transcript": local} if local and Path(local).is_file() else None
    return _dumps(model.build(raw, info, meta))


@mcp.tool()
def list_sessions_raw(status_filter: str = "", limit: int = 10, query: str = "", full: bool = False) -> str:
    """Diagnostic: unprocessed session objects from the API.

    Args:
        status_filter: 'active' (non-archived), an API session_status, or '' for all.
        limit: Maximum number of session objects to return (default 10, 0 for all).
        query: Keep only sessions whose ID or title contains this text (case-insensitive).
        full: Keep bulky and sensitive fields (mcp_config, device proof) instead of omitting them.
    """
    payload = _with_retry(lambda c: c.list_sessions_raw())
    data = [
        s
        for s in payload.get("data", [])
        if _matches_status(s.get("session_status", ""), status_filter) and _matches_query(s, query)
    ]
    api_page = {k: v for k, v in payload.items() if k != "data"}
    api_page["count"] = len(payload.get("data", []))
    shown = data[:limit] if limit > 0 else data
    if not full:
        shown = [_slim(s) for s in shown]
    return _dumps({"matched": len(data), "returned": len(shown), "api_page": api_page, "sessions": shown})


@mcp.tool()
def read_session(
    sid: str = "",
    session_id: str = "",
    last_n: int = 20,
    since_event_id: str = "",
    before: str = "",
    roles: list[str] | None = None,
    max_chars: int = 8000,
    include_tool_output: bool = False,
    format: str = "json",
) -> str:
    """Read the conversation of a Claude Code session.

    Returns JSON: events[] with event_id, role, text and ts, oldest first. Secrets are masked.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        last_n: Number of events to return (default 20). Only events of the requested roles count.
        since_event_id: Return what happened after this event (an event_id from an earlier result),
            oldest first. If more follows than fits, 'truncated' is true and 'next_since_event_id'
            continues from the last event returned.
        before: Without since_event_id: read events older than this point instead of the newest
            ones. Either an event_id or an ISO date/time such as '2026-11-05'.
        roles: Which roles to return: user, assistant, tool, interrupted, error. Default: all but
            tool. A tool event is one line naming the tool and what it ran, with 'outcome': ok,
            error, blocked (stopped by a rule or hook) or denied (refused by the user). 'ok' means
            the call ran and the tool reported no error, not that the command achieved its goal.
        max_chars: Hard upper bound on the total size of the event texts (default 8000).
        include_tool_output: With the tool role, also return tool results, cut to their first line.
        format: 'json' (default) or 'text' for a plain transcript without tool events.
    """
    session_id = _resolve_sid(sid, session_id)
    before = before.strip()
    since_event_id = since_event_id.strip()
    if format == "text":
        return _read_session_text(session_id, last_n, before, max_chars)
    try:
        if format != "json":
            raise ValueError("format must be 'json' or 'text'")
        role_set = set(roles or DEFAULT_ROLES)
        if role_set - set(ROLES):
            raise ValueError(f"unknown role: {sorted(role_set - set(ROLES))}; allowed: {list(ROLES)}")
        if since_event_id and not _UUID_RE.match(since_event_id):
            raise ValueError("since_event_id must be an event_id from an earlier result")
        if since_event_id and before:
            raise ValueError("use either since_event_id or before, not both")
    except ValueError as e:
        return _error("invalid_argument", str(e))

    outcomes: dict[str, str] = {}

    def entry(event: dict) -> dict | None:
        made = _entry(event, include_tool_output, outcomes)
        return made if made and made["role"] in role_set else None

    wanted = lambda e: entry(e) is not None  # noqa: E731
    out: dict = {}
    if since_event_id:
        events, more = _since(session_id, since_event_id, wanted, last_n)
        outcomes.update(control.tool_outcomes(events))
        entries = [made for made in map(entry, events) if made]
        kept, dropped = _fit_entries(entries[:last_n], max_chars, keep="oldest")
        truncated = more or dropped > 0 or len(entries) > last_n
        out = {"events": kept, "truncated": truncated}
        if kept:
            out["next_since_event_id"] = kept[-1]["event_id"] if truncated else events[-1].get("uuid")
        else:
            out["next_since_event_id"] = events[-1].get("uuid") if events else since_event_id
        if events and not truncated:
            out["newest_event_at"] = events[-1].get("created_at")
    else:
        events, info = _conversation(session_id, last_n, before, shown=wanted)
        outcomes.update(control.tool_outcomes(info.pop("window", [])))
        entries = [made for made in map(entry, events) if made]
        kept, dropped = _fit_entries(entries, max_chars, keep="newest")
        out = {"events": kept, "truncated": dropped > 0}
        # Fewer events than asked for, with paging back not cut short, means the start was reached.
        reached_start = len(entries) < last_n and info.get("back_pages", 0) < BEFORE_ID_MAX_PAGES
        if kept and (dropped or not reached_start):
            out["older_before"] = kept[0]["event_id"]
        if not before:
            # The newest event of the session, whatever its role: a cursor, not a message.
            out["next_since_event_id"] = info.get("last_event_id")
            out["newest_event_at"] = info["newest_event_at"]
        if not info["complete"]:
            out["warning"] = _incomplete_note(info)
        elif before and not info["reached_before"]:
            out["warning"] = f"did not reach {before} within the paging limit; nothing that old was read"
    return json.dumps(out, indent=2, ensure_ascii=False, default=str)


def _read_session_text(session_id: str, last_n: int, before: str, max_chars: int) -> str:
    events, info = _conversation(session_id, last_n, before)

    lines, dropped = _fit([_render(e) for e in events], max_chars)
    kept_events = events[len(events) - len(lines) :] if lines else []

    notes = []
    if not info["complete"]:
        notes.append(f"WARNING: {_incomplete_note(info)}")
    if before and not info["reached_before"]:
        notes.append(f"WARNING: did not reach {before} within the paging limit; nothing that old was read.")
    scope = f"before {before}" if before else "newest"
    notes.append(f"Showing {len(lines)} conversation events ({scope}).")
    if not before:
        notes.append(f"Newest event of any kind in the session: {info['newest_event_at']}.")
    if dropped:
        notes.append(f"TRUNCATED to max_chars={max_chars}: {dropped} of the requested events left out.")
    if kept_events:
        notes.append(f"Older events: call again with before={kept_events[0].get('uuid')}")
    return SEPARATOR.join(["\n".join(notes), *lines])


@mcp.tool()
def get_session_events(
    sid: str = "",
    session_id: str = "",
    event_types: str = "",
    last_n: int = 50,
    subtypes: str = "",
    max_chars: int = 20000,
    full: bool = False,
) -> str:
    """Get raw events from a session, optionally filtered by type.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        event_types: Comma-separated types to filter (e.g. 'user,assistant'). Empty for all.
        last_n: Number of recent events to return (default 50). Only the recent end of the
            session is searched (a few thousand events), not its whole history.
        subtypes: Comma-separated subtypes to filter (e.g. 'init'). Empty for all.
        max_chars: Upper bound on the size of the returned events (default 20000). The newest
            events are kept; 'omitted_for_size' says how many older ones were left out.
        full: Keep bulky payloads (answers to client queries such as get_context_usage, and long
            lists in init events) instead of replacing them with a size note.
    """
    session_id = _resolve_sid(sid, session_id)
    type_set = {t.strip() for t in event_types.split(",")} if event_types else None
    subtype_set = {t.strip() for t in subtypes.split(",")} if subtypes else None

    def want(event: dict) -> bool:
        return (type_set is None or event.get("type") in type_set) and (
            subtype_set is None or event.get("subtype") in subtype_set
        )

    events, info = _tail(session_id, want=want, n=last_n)
    matching = [e for e in events if want(e)][-last_n:]
    if not full:
        matching = [_compact_event(e) for e in matching]
    kept: list[dict] = []
    used = 0
    for event in reversed(matching):
        size = len(json.dumps(event, default=str))
        if kept and used + size > max_chars:
            break
        kept.append(event)
        used += size
    kept.reverse()
    out = {"history": info, "searched_events": len(events), "events": kept}
    if len(kept) < len(matching):
        out["omitted_for_size"] = len(matching) - len(kept)
    return _dumps(out)


@mcp.tool()
def probe_events(sid: str, params: str = "") -> str:
    """Diagnostic: fetch one page of a session's events with arbitrary query parameters.

    Returns, per variant, the page envelope and the position of its first and last
    event, without event contents. Used to find out how the events endpoint paginates.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        params: Query parameters as 'key=value&key=value'. Several variants can be
            tried in one call, separated by ';' (e.g. 'limit=3; limit=3&order=desc').
    """

    def position(event: dict) -> dict:
        return {k: event.get(k) for k in ("uuid", "type", "subtype", "created_at")}

    def probe(variant: str) -> dict:
        query = dict(pair.split("=", 1) for pair in variant.split("&") if "=" in pair)
        try:
            page = _with_retry(lambda c: c.get_events_page(sid, query))
        except req_lib.HTTPError as e:
            resp = e.response
            return {
                "sent_params": query,
                "http_error": resp.status_code if resp is not None else None,
                "body": resp.text[:400] if resp is not None else str(e),
            }
        data = page.get("data", [])
        return {
            "sent_params": query,
            "envelope": {k: v for k, v in page.items() if k != "data"},
            "count": len(data),
            "first": position(data[0]) if data else None,
            "last": position(data[-1]) if data else None,
        }

    variants = [v.strip() for v in params.split(";")] if params.strip() else [""]
    return _dumps([probe(v) for v in variants if v or len(variants) == 1], indent=2, default=str)


def _audit_turn(tool: str, sid: str, result: dict) -> None:
    """Record how a watched turn ended when a rule, a hook or the user stopped something in it."""
    blocked = len(result.get("tools_blocked") or [])
    denied = len(result.get("permission_denied") or [])
    if blocked or denied or result.get("pending"):
        waiting = " waiting_for_user" if result.get("pending") else ""
        summary = f"turn: blocked_by_policy={blocked} denied_by_user={denied}{waiting}"
        model.audit(tool, sid, summary, str(result.get("status")))


def _send_message(sid: str, text: str, wait: bool, timeout_s: int, queue: bool) -> str:
    sid = _resolve_sid(sid, "")
    if not text.strip():
        raise ValueError("text is empty")
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    status = model.status(raw)
    if status == "offline":
        raise ToolError(
            "offline",
            "The session's local process is not running, so it cannot receive messages.",
            "Peter has to resume it on the Mac (claude --resume, or the session's own app); then send again.",
        )
    if status == "archived":
        raise ValueError("the session is archived")
    tail, info = None, None
    if status == "running" and not queue:
        tail, info = _tail(full_id, n=1)
        if not (info["complete"] and control.turn_has_ended(tail)):
            raise ToolError("busy", "The session is in the middle of a turn.", "Wait, or pass queue: true.")

    cursor = ""
    if wait:
        if tail is None:
            tail, info = _tail(full_id, n=1)
        if not info["complete"]:
            raise ToolError(
                "timeout", f"Not sent: {_incomplete_note(info)}", "Call again with the same arguments."
            )
        cursor = tail[-1].get("uuid", "") if tail else ""

    config = control.load_config()
    message_id = str(uuid.uuid4())
    _with_retry(lambda c: c.send_message(full_id, control.tagged(config, text), message_id))
    model.audit("send_message", full_id, control.digest(text), "sent")
    client = _get_client()
    try:
        client.send_presence(full_id)
    except req_lib.RequestException:
        logger.info("presence heartbeat failed", exc_info=True)
    if not wait:
        return _dumps({"message_id": message_id, "status": "sent"})

    result = control.wait_for_reply(client, full_id, cursor, timeout_s)
    _audit_turn("send_message", full_id, result)
    return _dumps({"message_id": message_id, **result})


@mcp.tool()
async def send_message(
    sid: str, text: str, wait: bool = False, timeout_s: int = 120, queue: bool = False
) -> str:
    """Send a message to a session, optionally waiting for its reply.

    The message is prefixed with the sender tag (default '[orchestrator]') so the session and
    its owner can tell it from the user's own messages. Every call is written to the audit log.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        text: The message.
        wait: If true, wait until the session finishes its turn, starts waiting for the user
            (status waiting_permission / waiting_question with 'pending'), or timeout_s passes
            (status running, timed_out true). Otherwise return the message_id at once.
        timeout_s: How long to wait (default 120).
        queue: Send even if the session is in the middle of a turn (otherwise error 'busy').
    """
    return await asyncio.to_thread(_errors(_send_message, "send_message"), sid, text, wait, timeout_s, queue)


def _wait_session(sid: str, timeout_s: int, through_permission: bool) -> str:
    sid = _resolve_sid(sid, "")
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    tail, info = _tail(full_id, want=lambda e: e.get("type") == "user", n=1)
    if not info["complete"]:
        raise ToolError("timeout", _incomplete_note(info), "Call again with the same arguments.")
    cursor = tail[-1].get("uuid", "") if tail else ""
    result = control.wait_for_reply(
        _get_client(),
        full_id,
        cursor,
        timeout_s,
        initial_events=control.current_turn(tail),
        stop_on_pending=not through_permission,
    )
    _audit_turn("wait_session", full_id, result)
    return _dumps(result)


@mcp.tool()
async def wait_session(sid: str, timeout_s: int = 120, through_permission: bool = True) -> str:
    """Wait for the current turn of a session to end, without sending anything.

    Use it after send_message returned waiting_permission or timed out: the result covers the
    whole current turn, including a permission request the user denied (permission_denied)
    and tool calls stopped by a rule (tools_blocked).

    Args:
        sid: The session ID (with or without 'session_' prefix).
        timeout_s: How long to wait (default 120).
        through_permission: Keep waiting while the session waits for the user's decision
            (default true). If false, return as soon as a request is waiting.
    """
    return await asyncio.to_thread(_errors(_wait_session), sid, timeout_s, through_permission)


def _interrupt_session(sid: str) -> str:
    sid = _resolve_sid(sid, "")
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    before = model.status(raw)
    if before != "running":
        return _dumps(
            {"status": before, "was_running": False, "stopped": False, "interrupt_confirmed": False}
        )
    tail, info = _tail(full_id, n=1)
    cursor = tail[-1].get("uuid", "") if tail and info["complete"] else ""
    _with_retry(lambda c: c.send_interrupt(full_id))
    after = before
    for _ in range(8):
        time.sleep(1.5)
        after = model.status(_with_retry(lambda c: c.get_session(full_id)))
        if after != "running":
            break
    stopped = after != "running"
    confirmed = False
    if stopped and cursor:
        page = _with_retry(lambda c: c.get_events_page(full_id, {"after_id": cursor}))
        confirmed = control.interrupt_evidence(page.get("data", []))
    model.audit("interrupt_session", full_id, "", f"stopped={stopped} confirmed={confirmed}")
    out: dict = {"status": after, "was_running": True, "stopped": stopped, "interrupt_confirmed": confirmed}
    if not stopped:
        out["note"] = "Interrupt was sent but the session is still running; it may not have been delivered."
    elif not confirmed:
        out["note"] = (
            "The session is no longer running, but nothing shows that the interrupt caused it: "
            "the turn may have ended by itself. Background tasks of the session are not stopped."
        )
    return _dumps(out)


@mcp.tool()
async def interrupt_session(sid: str) -> str:
    """Stop the current turn of a session and report its status afterwards.

    Args:
        sid: The session ID (with or without 'session_' prefix).
    """
    return await asyncio.to_thread(_errors(_interrupt_session, "interrupt_session"), sid)


START_VISIBLE_TIMEOUT_S = 45


def _start_session(
    cwd: str, prompt: str, title: str, jira_key: str, branch: str, permission_mode: str
) -> str:
    config = control.load_config()
    if not prompt.strip():
        raise ValueError("prompt is empty")
    if permission_mode not in control.permission_modes(config):
        raise ToolError(
            "invalid_argument",
            f"permission_mode must be one of {list(control.permission_modes(config))}",
            "Modes that skip prompts are never offered; 'auto' needs allow_auto_mode in the config.",
        )
    path = control.resolve_allowed_dir(config, cwd)
    if path is None:
        raise ToolError(
            "cwd_not_allowed",
            f"{cwd} is not an allowed directory.",
            f"Allowed (including subdirectories): {config['allowed_dirs']}",
        )
    if not os.path.isdir(path):
        raise ValueError(f"{path} does not exist")

    meta = model.MetaStore()
    raws = _raw_sessions()
    running = [
        r
        for r in raws
        if meta.get(r["id"]).get("started_by") == control.STARTED_BY and model.status(r) == "running"
    ]
    if len(running) >= config["max_running"]:
        raise ToolError(
            "limit_reached",
            f"{len(running)} orchestrator-started sessions are running (limit {config['max_running']}).",
            "Wait for one to finish its turn.",
        )

    title = (title or jira_key or "cc-tap session").strip()
    if any((r.get("title") or "") == title and model.status(r) != "archived" for r in raws):
        title = f"{title} {uuid.uuid4().hex[:4]}"  # the new session is recognised by its title
    if branch:
        prompt = f"Work on git branch '{branch}' (create it if it does not exist).\n\n{prompt}"
    command = control.start_command(config, prompt, title, permission_mode)
    started_at = time.time()
    try:
        done = control.launch(command, path)
    except (OSError, subprocess.SubprocessError) as e:
        model.audit("start_session", "", f"{title} in {path}", f"launch_failed: {e}")
        raise ToolError(
            "bridge_error", f"Could not run {config['claude_bin']}: {e}", "Is Claude Code installed?"
        ) from e
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()[-600:]
        model.audit("start_session", "", f"{title} in {path}", f"exit_{done.returncode}")
        raise ToolError(
            "bridge_error", f"claude exited with {done.returncode}: {detail}", "Nothing was started."
        )

    found = None
    deadline = time.time() + START_VISIBLE_TIMEOUT_S
    while found is None and time.time() < deadline:
        time.sleep(3)
        found = control.find_started(_raw_sessions(), title, started_at)
    if found is None:
        model.audit("start_session", "", f"{title} in {path}", "started_but_not_visible")
        raise ToolError(
            "bridge_error",
            f"The session was started locally (title '{title}') but did not appear in the "
            "session list, so cc-tap cannot reach it.",
            "It probably runs without Remote Control. Check 'claude agents' on the Mac.",
        )
    stored = {"started_by": control.STARTED_BY, **({"jira_key": jira_key} if jira_key else {})}
    meta.set(found["id"], stored)
    model.audit("start_session", found["id"], f"{title} in {path} prompt {control.digest(prompt)}", "started")
    out = model.build(found, {"cwd": path, "branch": None, "worktree": None}, stored)
    return _dumps(out)


@mcp.tool()
async def start_session(
    cwd: str,
    prompt: str,
    title: str = "",
    jira_key: str = "",
    branch: str = "",
    permission_mode: str = "default",
) -> str:
    """Start a new background Claude Code session in an allowed directory and return it.

    The session runs as a Claude Code background agent with Remote Control. Before it edits
    files, Claude Code moves a background session into its own git worktree.

    Args:
        cwd: Working directory; must be one of the allowed directories or below one.
        prompt: The task. It is prefixed with the sender tag.
        title: Session title (default: the jira_key).
        jira_key: Issue key stored in the session's meta.
        branch: Git branch the session is told to work on.
        permission_mode: default, acceptEdits or plan ('auto' only if enabled in the config).
    """
    return await asyncio.to_thread(
        _errors(_start_session, "start_session"), cwd, prompt, title, jira_key, branch, permission_mode
    )


def main():
    parser = argparse.ArgumentParser(description="cc-tap: MCP server for Claude Code sessions")
    parser.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
        help="MCP transport",
    )
    args = parser.parse_args()

    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
