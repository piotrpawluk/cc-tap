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

from cc_tap import control, headless, model, turns, wire, worker
from cc_tap.auth import load_oauth_token, load_org_uuid
from cc_tap.client import CCRClient, extract_text
from cc_tap.guard import scratch_root
from cc_tap.local import LinkStore, git_info, link_many, local_info, read_local_info
from cc_tap.redact import redact, redact_text
from cc_tap.tail import CursorStore, extend_back, read_tail, state_path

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


# Whether results are shortened for a reading model (see wire.py). Set at start-up from the
# configuration; off here so that the tools' full, regular objects can be tested as such.
COMPACT = False


def _shape(value, full: bool = False):
    return wire.compact(value, wire.HandleStore().handle, full=full) if COMPACT else value


def _dumps(value, full: bool = False, raw: bool = False, **_ignored) -> str:
    """Serialise a tool result as compact JSON with secrets masked.

    The reader is a model: no indentation, and non-ASCII text is written as is, because
    an escaped character costs several tokens where the character itself costs about one.
    `raw` leaves the value as it is, for the diagnostic tools; `full` keeps the long
    session ID beside the handle.
    """
    value = redact(value)
    if not raw:
        value = _shape(value, full)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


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


def _tail(session_id: str, want=None, n: int = 50, budget_s: float = 45.0) -> tuple[list[dict], dict]:
    """Most recent events of a session (oldest first) and how they were read."""
    return _with_retry(lambda c: read_tail(c, CursorStore(), session_id, want=want, n=n, budget_s=budget_s))


def _remember(session_id: str, facts: dict) -> dict:
    """Merge facts observed about a session into its stored meta; returns the meta."""
    store = model.MetaStore()
    meta = store.get(session_id)
    meta["observed"] = model.merge_observed(meta.get("observed"), facts)
    store.set(session_id, meta)
    return meta


def _observe_session(session_id: str, as_of: str = "", budget_s: float = 20.0) -> dict | None:
    """Read the recent events of a session and remember what they show; None if not caught up."""
    # Read far enough back to include the session's last messages: after the first read only
    # the events that arrived since are returned, which may be a single housekeeping event.
    spoke = lambda e: bool(control._assistant_text(e).strip())  # noqa: E731
    events, info = _tail(session_id, want=spoke, n=2, budget_s=budget_s)
    if not info["complete"]:
        return None
    return _remember(session_id, {**control.observe(events), "as_of": as_of})


ENRICH_MAX_SESSIONS = 8
ENRICH_BUDGET_S = 12.0
ENRICH_RECENT_S = 48 * 3600


def _enrich(raws: list[dict]) -> None:
    """Refresh what cc-tap has observed about the sessions that changed since it last looked.

    The session list says nothing about permission mode, background tasks, the last message
    or merge request links; those come from events. Only live or recently active local
    sessions are read, a few per call and within a time budget.
    """
    meta = model.MetaStore()
    deadline = time.monotonic() + ENRICH_BUDGET_S
    done = 0
    for raw in sorted(raws, key=lambda r: r.get("updated_at") or "", reverse=True):
        if done >= ENRICH_MAX_SESSIONS or time.monotonic() > deadline:
            break
        recent = time.time() - model.epoch(raw.get("updated_at", "")) < ENRICH_RECENT_S
        if not (model.worker_alive(raw) or recent):
            continue
        observed = meta.get(raw["id"]).get("observed") or {}
        if observed.get("as_of") == raw.get("updated_at"):
            continue
        try:
            _observe_session(raw["id"], as_of=raw.get("updated_at") or "", budget_s=5.0)
        except (req_lib.RequestException, ValueError):
            logger.info("could not read events of %s", raw.get("id"), exc_info=True)
        done += 1


def _keep_derived_jira_key(session: dict, meta: dict) -> None:
    """Store an issue key found in passing, so it survives when its source text changes.

    A key read from a turn summary disappears when the next turn writes a new summary.
    """
    if "jira_key" not in meta and session["meta"]["jira_key"]:
        store = model.MetaStore()
        stored = store.get(session["sid"])
        if "jira_key" not in stored:
            stored.update({"jira_key": session["meta"]["jira_key"], "jira_key_source": "derived"})
            store.set(session["sid"], stored)


def _incomplete_note(info: dict) -> str:
    return (
        f"history is INCOMPLETE: still catching up with a long session (read {info['forward_events']} "
        f"events this call, newest from {info['newest_event_at']}). Later events exist but are not shown. "
        "Progress is saved; call again to continue."
    )


def _resolve_sid(sid: str, session_id: str) -> str:
    """The session ID a tool was given, which may be a handle (s7) or a Jira key (PC-1001).

    `sid` is the preferred name. `session_id` is kept for older callers, but some
    transports drop an argument with that name before it reaches the server.
    """
    value = (sid or session_id or "").strip()
    if not value:
        msg = "Missing session ID: pass it as 'sid' (the 'session_id' argument did not arrive or was empty)."
        raise ValueError(msg)
    if wire.is_handle(value):
        known = wire.HandleStore().sid(value)
        if not known:
            raise ToolError(
                "not_found", f"No session has the handle {value}.", "Handles come from list_sessions."
            )
        return known
    if wire.is_jira_key(value):
        return _sid_for_jira_key(value)
    return value


def _sid_for_jira_key(key: str) -> str:
    """The one open session working on a Jira issue; raises if there is none or several."""
    meta = model.MetaStore()
    found = [
        sid
        for sid, stored in meta._load().items()
        if isinstance(stored, dict) and stored.get("jira_key") == key and not stored.get("closed")
    ]
    if len(found) > 1:
        # Sessions archived outside cc-tap carry no mark here; the session list knows them.
        archived = {r["id"].replace("session_", "") for r in _raw_sessions() if model.status(r) == "archived"}
        found = [sid for sid in found if sid.replace("session_", "") not in archived]
    if not found:
        raise ToolError(
            "not_found", f"No open session is known for {key}.", "Use a handle from list_sessions."
        )
    if len(found) > 1:
        handles = sorted(wire.HandleStore().handle(_session_prefixed(sid)) for sid in found)
        raise ToolError(
            "ambiguous",
            f"{len(found)} open sessions work on {key}: {', '.join(handles)}.",
            "Pass one of these handles instead of the Jira key.",
        )
    return _session_prefixed(found[0])


def _session_prefixed(sid: str) -> str:
    return sid if sid.startswith(("session_", headless.PREFIX)) else f"session_{sid}"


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

    def __init__(self, code: str, message: str, hint: str = "", **extra):
        super().__init__(message)
        self.code, self.message, self.hint, self.extra = code, message, hint, extra


def _error(code: str, message: str, hint: str = "", **extra) -> str:
    return _dumps({"error": {"code": code, "message": message, "hint": hint}, **extra})


def _errors(fn, audit_as: str = ""):
    """Turn failures of a tool into the fixed error shape instead of an exception.

    With `audit_as`, a refused or failed call is also written to the audit log, with the
    tool's first argument (the sid, or the cwd for start_session) as its subject.
    """

    def refused(args, code: str, message: str, hint: str = "", **extra) -> str:
        if audit_as:
            subject = str(args[0]) if args else ""
            content = (
                control.digest(str(args[1])) if len(args) > 1 and audit_as != "interrupt_session" else ""
            )
            if audit_as == "start_session":
                model.audit(audit_as, "", f"{subject} prompt {content}".strip(), f"refused: {code}")
            else:
                model.audit(audit_as, subject, content, f"refused: {code}")
        return _error(code, message, hint, **extra)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            return refused(args, e.code, e.message, e.hint, **e.extra)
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


def _local_record(sid: str) -> dict:
    """The record of a session run with `claude -p`, brought up to date; raises if unknown."""
    record = headless.load(sid)
    if record is None:
        raise ToolError("not_found", "No such session.", "Check the sid with list_sessions.")
    return headless.refresh(record)


def _local_object(record: dict) -> dict:
    out = headless.session_object(record, model.MetaStore().get(record["sid"]), git_info(record["cwd"]))
    return _mark_cold(out, control.load_config())


def _local_objects() -> list[dict]:
    return [_local_object(headless.refresh(record)) for record in headless.records()]


def _local_turn(tool: str, record: dict, detail: str = "") -> dict:
    result = headless.turn_result(record)
    _audit_turn(tool, record["sid"], result)
    return _present_turn(record["sid"], result, detail)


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
    _enrich(local_raws)
    meta = model.MetaStore()
    sessions = []
    for r in raws:
        stored = meta.get(r["id"])
        session = model.build(r, local.get(r["id"]), stored)
        _keep_derived_jira_key(session, stored)
        sessions.append(session)
    config = control.load_config()
    remote = headless.remote_account(config)
    for session in sessions:
        _mark_cold(session, config)
        if remote:
            session["account"] = remote
    sessions += _local_objects()  # sessions run with `claude -p` live on this machine only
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
    fields: list[str] | None = None,
) -> str:
    """Sessions with repo, branch, status and Jira key; local ones active in the last 14 days.

    Args:
        status: Keep only these statuses.
        cwd_prefix: Keep only sessions working at or below this directory.
        jira_key: Keep only sessions for this issue key.
        query: Text the title or ID must contain.
        updated_after: ISO date or time replacing the 14-day window ('1970-01-01' for all).
        origin: 'local' (default), 'cloud' or 'all'.
        limit: Page size (default 50).
        cursor: 'next_cursor' of the previous page.
        fields: Columns to return; default id, status, jira, stage, title, repo, branch, last,
            pending, ctx, cold. Also: cwd, worktree, mode, created, last_assistant, preview, mr,
            alive, model, effort.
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
    if COMPACT:
        unknown_fields = set(fields or []) - set(wire.SESSION_COLUMNS)
        if unknown_fields:
            raise ValueError(
                f"unknown fields: {sorted(unknown_fields)}; allowed: {list(wire.SESSION_COLUMNS)}"
            )
        shaped = _shape(redact({"sessions": page}))["sessions"]
        out["sessions"] = wire.table(shaped, wire.SESSION_COLUMNS, fields or wire.DEFAULT_SESSION_COLUMNS)
    if unlinked:
        out["linking_pending"] = unlinked
        out["note"] = (
            f"{unlinked} local session(s) not yet matched to a transcript (cwd unknown); call again."
        )
    return _dumps(out)


@mcp.tool()
@_errors
def board(cwd_prefix: str = "", updated_after: str = "", include_archived: bool = False) -> str:
    """One row per session, grouped by Jira key: the daily overview.

    Args:
        cwd_prefix: Keep only sessions working at or below this directory.
        updated_after: ISO date or time replacing the 14-day window.
        include_archived: Also show archived and closed sessions.
    """
    sessions, unlinked = _session_objects("local", updated_after)
    rows = []
    for s in sessions:
        if not _under(s["cwd"], cwd_prefix):
            continue
        if s["status"] == "archived" and not include_archived:
            continue
        row = {
            "jira_key": s["meta"]["jira_key"],
            "stage": s["meta"]["stage"],
            "status": s["status"],
            "title": s["title"] if len(s["title"]) <= 40 else s["title"][:39] + "…",
            "sid": s["sid"],
        }
        if s["pending"]:
            row["pending"] = s["pending"]["text"][:80]
        if s["meta"]["mr_url"]:
            row["mr_url"] = s["meta"]["mr_url"]
        if s["permission_mode"] in model.BYPASS_MODES:
            row["bypass"] = True  # this session runs without permission prompts
        if s.get("account"):
            row["account"] = s["account"]
        rows.append(row)
    rows.sort(key=lambda r: (r["jira_key"] is None, r["jira_key"] or ""))
    out: dict = {"rows": rows}
    if unlinked:
        out["linking_pending"] = unlinked
    if COMPACT:
        columns = {
            "jira": lambda r: r.get("jira_key"),
            "stage": lambda r: r.get("stage"),
            "status": lambda r: r.get("status"),
            "title": lambda r: r.get("title"),
            "id": lambda r: r.get("id"),
            "pending": lambda r: r.get("pending"),
            "mr": lambda r: r.get("mr_url"),
            "bypass": lambda r: r.get("bypass"),
            "account": lambda r: r.get("account"),
        }
        out["board"] = wire.table(_shape(redact(out.pop("rows"))), columns, list(columns))
    return _dumps(out)


@mcp.tool()
@_errors
def get_session(sid: str, fields: list[str] | None = None) -> str:
    """Everything known about one session, including its full ID, model and context size.

    Args:
        sid: Handle, Jira key or session ID.
        fields: Keep only these top-level fields.
    """
    sid = _resolve_sid(sid, "")
    if headless.is_local(sid):
        record = _local_record(sid)
        out = _local_object(record)
        last = record.get("last") or {}
        out["local"] = {
            "local_session_id": record["key"],
            "transcript": str(headless.transcript(record) or ""),
        }
        out["turns"] = record.get("turn")
        report = control.parse_report(turns.read(record["key"]).get("text") or last.get("text") or "")
        if report and COMPACT:
            out["report"] = report
            out.pop("last_message_preview")
        if fields:
            out = {k: v for k, v in out.items() if k in fields or k == "sid"}
        return _dumps(out, full=True)
    raw = _with_retry(lambda c: c.get_session(sid))
    local = None
    if model.origin(raw) == "local":
        created_at = raw.get("created_at", "")
        full_id = raw.get("id", sid)
        local = _with_retry(
            lambda c: local_info(c, full_id, LinkStore(), CursorStore(), created_at=created_at)
        )
    ext = raw.get("external_metadata") or {}
    full_id = raw.get("id", sid)
    caught_up = True
    if model.origin(raw) == "local":
        caught_up = _observe_session(full_id, as_of=raw.get("updated_at") or "") is not None
    stored = model.MetaStore().get(full_id)
    out = model.build(raw, local, stored)
    _keep_derived_jira_key(out, stored)
    if not caught_up:
        out["warning"] = "Still reading this session's history; fields read from its events may be stale."
    _mark_cold(out, control.load_config())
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
    if COMPACT:
        last_turn = turns.read(_local_id(full_id)).get("text") or ""
        report = control.parse_report(last_turn) or control.parse_report(
            str(out.get("last_message_preview") or ""), loose=True
        )
        if report:  # the same shape a turn result has; the preview would only repeat it
            out["report"] = report
            out.pop("last_message_preview")
    if fields:
        out = {k: v for k, v in out.items() if k in fields or k == "sid"}
    return _dumps(out, full=True)


@mcp.tool()
@_errors
def set_meta(sid: str, jira_key: str = "", stage: str = "", mr_url: str = "") -> str:
    """Set a session's Jira key, stage or MR URL; '-' clears a field.

    Args:
        sid: Handle, Jira key or session ID.
        jira_key: Issue key, e.g. 'PC-866'.
        stage: One of the workflow stages (see guide).
        mr_url: Merge request URL.
    """
    sid = _resolve_sid(sid, "")
    if stage and stage != "-" and stage not in model.STAGES:
        raise ValueError(f"unknown stage {stage!r}; allowed: {list(model.STAGES)}")
    raw = (
        {"id": _local_record(sid)["sid"]}
        if headless.is_local(sid)
        else _with_retry(lambda c: c.get_session(sid))
    )
    store = model.MetaStore()
    meta = store.get(raw["id"])
    changes = {k: v for k, v in (("jira_key", jira_key), ("stage", stage), ("mr_url", mr_url)) if v}
    for key, value in changes.items():
        if value != "-":
            meta[key] = value
        elif key == "jira_key":
            meta[key] = None  # cleared on purpose: do not derive one again
            meta.pop("jira_key_source", None)
        else:
            meta.pop(key, None)
    if jira_key and jira_key != "-":
        meta.pop("jira_key_source", None)
    store.set(raw["id"], meta)
    model.audit("set_meta", raw["id"], json.dumps(changes, ensure_ascii=False), "ok")
    if headless.is_local(raw["id"]):
        return _dumps(_local_object(_local_record(raw["id"])))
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
    return _dumps(
        {"matched": len(data), "returned": len(shown), "api_page": api_page, "sessions": shown}, raw=True
    )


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
    """What was said in a session, newest last, as {event_id, role, text, ts} entries.

    Args:
        sid: Handle, Jira key or session ID.
        last_n: How many entries (default 20).
        since_event_id: Return only entries after this event ('next_since_event_id' of a previous read).
        before: An event_id or ISO time; read backwards from there.
        roles: Keep only these roles: user, assistant, tool, error, interrupted.
        max_chars: Hard limit on the total text length.
        include_tool_output: Add the first line of each tool result.
        format: 'json' (default) or 'text'.
    """
    session_id = _resolve_sid(sid, session_id)
    if headless.is_local(session_id):
        wanted = tuple(roles) if roles else DEFAULT_ROLES
        entries, cut = headless.conversation(_local_record(session_id), last_n, wanted, max_chars)
        if format == "text":
            return SEPARATOR.join(f"[{e['role'].upper()} {e['ts']}] {e['text']}" for e in entries)
        return _dumps({"events": entries, "truncated": cut})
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
    return json.dumps(_shape(out), separators=(",", ":"), ensure_ascii=False, default=str)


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
    return _dumps([probe(v) for v in variants if v or len(variants) == 1], raw=True)


def _audit_turn(tool: str, sid: str, result: dict) -> None:
    """Record how a watched turn ended when a rule, a hook or the user stopped something in it."""
    blocked = len(result.get("tools_blocked") or [])
    denied = len(result.get("permission_denied") or [])
    if blocked or denied or result.get("pending"):
        waiting = " waiting_for_user" if result.get("pending") else ""
        summary = f"turn: blocked_by_policy={blocked} denied_by_user={denied}{waiting}"
        model.audit(tool, sid, summary, str(result.get("status")))


def _capped(timeout_s: int, config: dict) -> tuple[int, dict]:
    """The wait actually used and, if it was shortened, a note for the result."""
    limit = int(config["max_wait_s"])
    if timeout_s <= limit:
        return max(timeout_s, 1), {}
    return limit, {"timeout_capped_to": limit}


def _not_sendable(status: str) -> ToolError | None:
    if status == "archived":
        return ToolError(
            "archived",
            "The session is archived, so it cannot receive messages.",
            "Peter has to resume it on the Mac (claude --resume, or the session's own app); then send again.",
        )
    if status == "offline":
        return ToolError(
            "offline",
            "The session's local process is not running, so it cannot receive messages.",
            "Peter has to resume it on the Mac (claude --resume, or the session's own app); then send again.",
        )
    return None


def _no_worker(full_id: str, message_id: str, waited_s: float) -> ToolError:
    _remember(full_id, {"unanswered_send_at": model._iso(time.time())})
    model.audit("send_message", full_id, f"message {message_id}", "not_picked_up")
    return ToolError(
        "offline",
        f"The message was stored, but nothing in the session reacted within {waited_s:.0f} s: "
        "its process is not running.",
        "Peter has to resume the session. The message may still run when it comes back, so check "
        "read_session first; to send again safely pass the same message_id.",
        message_id=message_id,
        delivered=True,
        picked_up=False,
    )


def _is_working(full_id: str) -> bool:
    """Whether the session list shows the session in the middle of a turn."""
    raw = _with_retry(lambda c: c.get_session(full_id))
    return model._state(raw, "session_status") == "running" or model._state(raw, "status_bucket") == "working"


def _picked_up(client, full_id: str, cursor: str, timeout_s: float) -> bool:
    """Whether the session shows a sign of life after a message was sent.

    Either its process emits an event, or the session list shows it working. Events alone
    are not enough: a session writing one long answer emits nothing until it is complete.
    """
    deadline = time.monotonic() + timeout_s
    seen = {cursor}
    while time.monotonic() < deadline:
        time.sleep(1.5)
        page = client.get_events_page(full_id, {"after_id": cursor} if cursor else None)
        fresh = [e for e in page.get("data", []) if e.get("uuid") not in seen]
        if any(control.from_worker(e) for e in fresh) or _is_working(full_id):
            return True
        seen.update(e.get("uuid") for e in fresh)
        cursor = fresh[-1].get("uuid") or cursor if fresh else cursor
    return False


def _finish_turn(tool: str, full_id: str, result: dict) -> dict:
    """Bookkeeping after watching a turn: audit, status for a dead process, fresh observations."""
    if result.pop("no_worker_activity", False):
        result["status"] = "offline"
        result["worker_alive"] = False
        result["note"] = "Nothing came from the session's process while waiting: it is not running."
        _remember(full_id, {"unanswered_send_at": model._iso(time.time())})
    else:
        try:
            _observe_session(full_id, budget_s=5.0)
        except (req_lib.RequestException, ValueError):
            logger.info("could not refresh observations of %s", full_id, exc_info=True)
    _audit_turn(tool, full_id, result)
    return result


RESPONSE_WITHOUT_REPORT_CHARS = 600


def _present_turn(full_id: str, result: dict, detail: str = "") -> dict:
    """Put the session's report line in front of its prose.

    A reply that ends with a report line is returned as `report`; the full text is then
    left out of shortened results unless `detail` is 'full', and read_session still has it.
    A reply without one is cut, so that a talkative session cannot fill the reader's context.
    """
    report = control.parse_report(str(result.get("response") or ""))
    if report:
        result["report"] = report
        if report.get("mr"):
            store = model.MetaStore()
            stored = store.get(full_id)
            if not stored.get("mr_url"):
                store.set(full_id, {**stored, "mr_url": report["mr"]})
    if COMPACT and detail != "full" and isinstance(result.get("response"), str):
        if report:
            result.pop("response")
        elif len(result["response"]) > RESPONSE_WITHOUT_REPORT_CHARS:
            result["response"] = result["response"][:RESPONSE_WITHOUT_REPORT_CHARS]
            result["response_cut"] = True
    return result


def _send_local(sid: str, text: str, wait: bool, timeout_s: int, detail: str) -> str:
    """One more turn of a session run with `claude -p`: a new process that resumes it."""
    record = _local_record(sid)
    state = headless.status(record)
    if state == "archived":
        raise ToolError("closed", "The session is closed.", "Start a new one.")
    if state == "running":
        raise ToolError(
            "busy",
            "The session is in the middle of a turn; one run with `claude -p` takes one message at a time.",
            "Wait for the turn (tick or wait_any), or call interrupt_session first.",
        )
    config = control.load_config()
    wait_s, capped = _capped(timeout_s, config)
    try:
        headless.spawn(config["claude_bin"], record, control.tagged(config, text))
    except OSError as e:
        raise ToolError(
            "bridge_error", f"Could not run {config['claude_bin']}: {e}", "Nothing was sent."
        ) from e
    model.audit("send_message", sid, control.digest(text), "sent")
    if not wait:
        return _dumps({"status": "sent", "picked_up": True, **capped})
    headless.wait(record, wait_s)
    return _dumps({**_local_turn("send_message", record, detail), **capped})


def _send_message(
    sid: str, text: str, wait: bool, timeout_s: int, queue: bool, message_id: str, detail: str = ""
) -> str:
    sid = _resolve_sid(sid, "")
    if not text.strip():
        raise ValueError("text is empty")
    if message_id and not _UUID_RE.match(message_id):
        raise ValueError("message_id must be a UUID")
    if headless.is_local(sid):
        return _send_local(sid, text, wait, timeout_s, detail)
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    stored = model.MetaStore().get(full_id)
    status = model.status(raw, stored.get("observed"), stored.get("closed"))
    refusal = _not_sendable(status)
    if refusal and status != "archived" and model.worker_alive(raw):
        refusal = None  # marked offline only by an earlier unanswered message: let this one try
    if refusal:
        raise refusal

    tail, info = _tail(full_id, n=1)
    if not info["complete"]:
        raise ToolError(
            "timeout", f"Not sent: {_incomplete_note(info)}", "Call again with the same arguments."
        )
    config = control.load_config()
    wait_s, capped = _capped(timeout_s, config)
    client = _get_client()
    size = model.context_size(raw.get("external_metadata") or {}).get("ctx") or 0
    idle_for = time.time() - model.epoch(raw.get("updated_at") or "")
    if status == "idle" and idle_for > int(config["cache_ttl_s"]) and size > int(config["cold_ctx_warn_k"]):
        capped = {
            **capped,
            "note": f"This session was idle past the cache lifetime: the message made it re-read {size}k "
            "tokens of context. For unrelated work, handoff_session or a new session is cheaper.",
        }

    already = next((i for i, e in enumerate(tail) if message_id and e.get("uuid") == message_id), None)
    if already is not None:
        # The same message was delivered by an earlier call: do not deliver it twice.
        if not wait:
            return _dumps({"message_id": message_id, "status": "sent", "duplicate": True})
        result = control.wait_for_reply(
            client, full_id, tail[-1].get("uuid", ""), wait_s, initial_events=tail[already + 1 :]
        )
        return _dumps(
            {
                "message_id": message_id,
                "duplicate": True,
                **_finish_turn("send_message", full_id, result),
                **capped,
            }
        )

    if status == "running" and not queue and not control.turn_has_ended(tail):
        raise ToolError("busy", "The session is in the middle of a turn.", "Wait, or pass queue: true.")

    cursor = tail[-1].get("uuid", "") if tail else ""
    message_id = message_id or str(uuid.uuid4())
    _with_retry(lambda c: c.send_message(full_id, control.tagged(config, text), message_id))
    model.audit("send_message", full_id, control.digest(text), "sent")
    try:
        client.send_presence(full_id)
    except req_lib.RequestException:
        logger.info("presence heartbeat failed", exc_info=True)

    pickup_s = float(config["pickup_timeout_s"])
    if not wait:
        if not _picked_up(client, full_id, cursor, pickup_s):
            raise _no_worker(full_id, message_id, pickup_s)
        _remember(full_id, {"unanswered_send_at": None, "last_user_at": model._iso(time.time())})
        return _dumps({"message_id": message_id, "status": "sent", "picked_up": True, **capped})

    result = control.wait_for_reply(
        client, full_id, cursor, wait_s, pickup_timeout_s=pickup_s, is_working=lambda: _is_working(full_id)
    )
    if result.get("no_worker_activity"):
        raise _no_worker(full_id, message_id, pickup_s)
    _remember(full_id, {"unanswered_send_at": None})
    turn = _present_turn(full_id, _finish_turn("send_message", full_id, result), detail)
    return _dumps({"message_id": message_id, **turn, **capped})


@mcp.tool()
async def send_message(
    sid: str,
    text: str,
    wait: bool = False,
    timeout_s: int = 100,
    queue: bool = False,
    message_id: str = "",
    detail: str = "",
) -> str:
    """Send a message to a session; with wait, return the result of the turn it starts.

    Args:
        sid: Handle, Jira key or session ID.
        text: The message. A text starting with '/' is sent as a slash command.
        wait: Wait for the turn to end and return its result (default false).
        timeout_s: How long to wait (default 100).
        queue: Send even if the session is in the middle of a turn (default false: busy error).
        message_id: A UUID of your own; sending the same one twice sends once.
        detail: 'full' returns the whole reply; by default a reply ending with a report line
            comes back as `report` only.
    """
    return await asyncio.to_thread(
        _errors(_send_message, "send_message"), sid, text, wait, timeout_s, queue, message_id, detail
    )


def _watcher_for(full_id: str, through_permission: bool) -> control.TurnWatcher:
    tail, info = _tail(full_id, want=control.is_typed_message, n=1)
    if not info["complete"]:
        raise ToolError("timeout", _incomplete_note(info), "Call again with the same arguments.")
    cursor = tail[-1].get("uuid", "") if tail else ""
    return control.TurnWatcher(cursor, control.current_turn(tail), stop_on_pending=not through_permission)


def _wait_session(sid: str, timeout_s: int, through_permission: bool) -> str:
    sid = _resolve_sid(sid, "")
    if headless.is_local(sid):
        wait_s, capped = _capped(timeout_s, control.load_config())
        return _dumps({**_local_turn("wait_session", headless.wait(_local_record(sid), wait_s)), **capped})
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    wait_s, capped = _capped(timeout_s, control.load_config())
    watcher = _watcher_for(full_id, through_permission)
    client = _get_client()
    deadline = time.monotonic() + wait_s
    result = watcher.done
    while result is None and time.monotonic() < deadline:
        time.sleep(1.5)
        result = watcher.poll(client, full_id)
    result = result or watcher.unfinished()
    if result.get("no_worker_activity") and model.worker_alive(_with_retry(lambda c: c.get_session(full_id))):
        # A quiet but attached session is simply between turns or in a long step.
        result.pop("no_worker_activity")
        result["note"] = "No events arrived while waiting; the session's process is attached."
    return _dumps({**_present_turn(full_id, _finish_turn("wait_session", full_id, result)), **capped})


@mcp.tool()
async def wait_session(sid: str, timeout_s: int = 100, through_permission: bool = True) -> str:
    """Wait for the current turn of a session to end, without sending anything.

    Use it after send_message returned waiting_permission or timed out: the result covers the
    whole current turn, including a permission request the user denied (permission_denied)
    and tool calls stopped by a rule (tools_blocked). A turn that ended while the session
    still has background tasks is not over; the wait goes on until the session really stops.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        timeout_s: How long to wait (default 100; capped at the configured max_wait_s).
        through_permission: Keep waiting while the session waits for the user's decision
            (default true). If false, return as soon as a request is waiting.
    """
    return await asyncio.to_thread(_errors(_wait_session), sid, timeout_s, through_permission)


CLOSABLE = ("idle", "offline", "error")
DROPPED_PREVIEW_CHARS = 100


def _close_local(sid: str, reason: str) -> dict:
    record = _local_record(sid)
    state = headless.status(record)
    if state == "archived":
        return {"sid": sid, "status": "archived", "already_closed": True, "dropped_messages": []}
    if state == "running":
        raise ToolError(
            "busy",
            "The session is running; only idle or failed sessions can be closed.",
            "Wait for it, or call interrupt_session first.",
        )
    record["closed"] = {"at": model._iso(time.time()), "reason": reason}
    headless.save(record)
    store = model.MetaStore()
    store.set(sid, {**store.get(sid), "closed": {**record["closed"], "dropped": []}})
    model.audit("close_session", sid, reason, "closed")
    return {"sid": sid, "status": "archived", "process": "not_running", "dropped_messages": []}


def _close_session(sid: str, reason: str) -> dict:
    sid = _resolve_sid(sid, "")
    if headless.is_local(sid):
        return _close_local(sid, reason)
    raw = _with_retry(lambda c: c.get_session(sid))
    full_id = raw.get("id", sid)
    store = model.MetaStore()
    stored = store.get(full_id)
    status = model.status(raw, stored.get("observed"), stored.get("closed"))
    if status == "archived":
        return {"sid": full_id, "status": "archived", "already_closed": True, "dropped_messages": []}
    if status not in CLOSABLE:
        raise ToolError(
            "busy",
            f"The session is {status}; only idle, offline or failed sessions can be closed.",
            "Wait for it, or call interrupt_session first.",
        )
    tail, info = _tail(full_id, n=1)
    if not info["complete"]:
        raise ToolError(
            "timeout", f"Not closed: {_incomplete_note(info)}", "Call again with the same arguments."
        )
    config = control.load_config()
    undelivered = control.undelivered_messages(tail, config)

    process = "not_running"
    if model.worker_alive(raw):
        # `claude stop` takes the short ID printed at the start, not the transcript's ID.
        bg_id = str(model.MetaStore().get(full_id).get("bg_id") or "")
        if not bg_id:
            transcript = LinkStore().get(full_id)
            local_id = Path(transcript).stem if transcript and not transcript.startswith("none:") else ""
            # Failing the listing, the short ID is the start of the transcript's own ID.
            bg_id = control.find_background_id(config, local_id, str(raw.get("title") or "")) or local_id[:8]
        process = control.stop_process(config, bg_id) if bg_id else "stop_failed: background ID unknown"

    archived_in_api, api_note = True, ""
    try:
        _with_retry(lambda c: c.archive_session(full_id))
    except req_lib.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        archived_in_api, api_note = False, f"The session API refused to archive it (HTTP {code})."
    except req_lib.RequestException as e:
        archived_in_api, api_note = False, f"The session API could not be reached: {e}"

    stored["closed"] = {"at": model._iso(time.time()), "reason": reason, "dropped": undelivered}
    store.set(full_id, stored)
    summary = f"{reason} | dropped={len(undelivered)} process={process} archived_in_api={archived_in_api}"
    model.audit("close_session", full_id, summary, "closed")
    out: dict = {
        "sid": full_id,
        "status": "archived",
        "process": process,
        "archived_in_api": archived_in_api,
        "dropped_messages": [
            {"message_id": m["message_id"], "text": m["text"][:DROPPED_PREVIEW_CHARS]} for m in undelivered
        ],
    }
    notes = [api_note] if api_note else []
    if not archived_in_api:
        notes.append("cc-tap treats the session as closed; it may still show as open in the Claude apps.")
    if undelivered:
        notes.append(
            "Dropped messages stay in the session's history and cannot be deleted there. They are blocked "
            "from running if the session is resumed with cc-tap's hooks; a session resumed without them "
            "may still run them."
        )
    if process.startswith("stop_failed"):
        notes.append("Its process could not be stopped from here; it keeps running until stopped by hand.")
    if notes:
        out["note"] = " ".join(notes)
    return out


@mcp.tool()
async def close_session(sid: str | list[str], reason: str = "") -> str:
    """Close sessions that are idle, offline or in error: stop the process and archive.

    The transcript, worktree and branch stay. Returns the orchestrator messages the session
    never read as dropped_messages.

    Args:
        sid: One or several handles, Jira keys or session IDs.
        reason: Why, for the audit log.
    """
    if isinstance(sid, list):
        return await close_sessions(sid, reason)
    return await asyncio.to_thread(
        _errors(lambda s, r: _dumps(_close_session(s, r)), "close_session"), sid, reason
    )


@mcp.tool()
async def close_sessions(sids: list[str], reason: str = "") -> str:
    """Close several sessions; returns the result or the error for each.

    Args:
        sids: Session IDs to close.
        reason: Why they are closed; written to the audit log.
    """

    def close_all() -> str:
        if not sids:
            raise ValueError("sids is empty")
        one = _errors(lambda s, r: _dumps(_close_session(s, r)), "close_session")
        return _dumps({"results": {sid: json.loads(one(sid, reason)) for sid in sids}})

    return await asyncio.to_thread(_errors(close_all))


def _full_id(sid: str) -> str:
    """The session's ID as the API spells it; raises if there is no such session."""
    resolved = _resolve_sid(sid, "")
    if headless.is_local(resolved):
        return _local_record(resolved)["sid"]
    return _with_retry(lambda c: c.get_session(resolved)).get("id", resolved)


def _wait_any_local(full_ids: list[str], timeout_s: int, detail: str) -> str:
    wait_s, capped = _capped(timeout_s, control.load_config())
    deadline = time.monotonic() + wait_s
    while True:
        states = {full_id: _local_record(full_id) for full_id in full_ids}
        first = next((f for f, record in states.items() if headless.status(record) != "running"), None)
        if first or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    others = {f: {"status": "running"} for f in full_ids if f != first}
    if first is None:
        return _dumps({"sid": None, "timed_out": True, "others": others, **capped})
    return _dumps(
        {"sid": first, **_local_turn("wait_any", states[first], detail), "others": others, **capped}
    )


def _wait_any(sids: list[str], timeout_s: int, through_permission: bool, detail: str = "") -> str:
    if not sids:
        raise ValueError("sids is empty")
    full_ids = [_full_id(sid) for sid in sids]
    here = [full_id for full_id in full_ids if headless.is_local(full_id)]
    if here and len(here) < len(full_ids):
        raise ToolError(
            "invalid_argument",
            "wait_any cannot watch Remote Control sessions and sessions run with `claude -p` in one call.",
            "Wait for each kind separately, or use tick.",
        )
    if here:
        return _wait_any_local(here, timeout_s, detail)
    wait_s, capped = _capped(timeout_s, control.load_config())
    watchers: dict[str, control.TurnWatcher] = {}
    for full_id in full_ids:
        watchers[full_id] = _watcher_for(full_id, through_permission)
    first, result = control.wait_for_any(_get_client(), watchers, wait_s)
    others = {
        full_id: {"status": "running", "background_tasks": control._task_names(w.tasks)}
        if w.tasks
        else {"status": "running"}
        for full_id, w in watchers.items()
        if full_id != first
    }
    if first is None:
        return _dumps({"sid": None, "timed_out": True, "others": others, **capped})
    turn = _present_turn(first, _finish_turn("wait_any", first, result), detail)
    return _dumps({"sid": first, **turn, "others": others, **capped})


@mcp.tool()
async def wait_any(
    sids: list[str] | str, timeout_s: int = 100, through_permission: bool = False, detail: str = ""
) -> str:
    """Wait for the first of the given sessions to end its turn or start waiting for Peter.

    Args:
        sids: One or several handles, Jira keys or session IDs.
        timeout_s: How long to wait (default 100).
        through_permission: Keep waiting while a session waits for Peter's decision (default false).
        detail: 'full' returns the whole reply instead of only its report line.
    """
    sids = [sids] if isinstance(sids, str) else sids
    return await asyncio.to_thread(_errors(_wait_any), sids, timeout_s, through_permission, detail)


TICK_KEPT = 20
HANDOFF_MACRO = f"/{worker.PLUGIN}:handoff"
HANDOFF_NOTE_WAIT_S = 90


def _mark_cold(session: dict, config: dict) -> dict:
    """Flag an idle session whose prompt cache has run out: its next turn re-reads everything."""
    idle_for = time.time() - model.epoch(session.get("last_activity_at") or "")
    if session.get("status") == "idle" and idle_for > int(config.get("cache_ttl_s") or 3600):
        session["cold"] = True
    return session


def _local_id(full_id: str) -> str:
    """The transcript ID of a linked local session, which is what its hooks know it by."""
    if headless.is_local(full_id):
        return headless.key(full_id)
    transcript = LinkStore().get(full_id)
    return Path(transcript).stem if transcript else ""


def _account_of(session: dict) -> dict:
    return {"account": session["account"]} if session.get("account") else {}


def _tick(since: str) -> str:
    sessions, _ = _session_objects("local", "")
    path = state_path("tick.json")
    try:
        store = json.loads(path.read_text())
    except (OSError, ValueError):
        store = {}
    snaps = store.get("snaps") if isinstance(store.get("snaps"), dict) else {}
    last = store.get("last", "")
    own = bool(since)  # a caller with its own cursor never moves the shared one
    fresh = since == "now"
    if since and not fresh and since not in snaps:
        raise ToolError("not_found", f"Cursor {since} is not kept any more.", "Call tick without since.")
    before = None if fresh else snaps.get(since or last)
    baseline = before is None
    times = store.get("times") if isinstance(store.get("times"), dict) else {}
    since_at = float(times.get(since or last) or 0)

    handle = wire.HandleStore().handle if COMPACT else (lambda sid: sid)
    snap: dict = {}
    done, waiting, errors = [], [], []
    for s in sessions:
        sid, status = s["sid"], s["status"]
        closed = status == "archived"
        if closed and (baseline or model.epoch(s["last_activity_at"] or "") <= since_at):
            continue  # closed before the last tick: nothing new can come from it
        turn = turns.read(_local_id(sid))
        marker = turn.get("prompt_id") or turn.get("at") or s["last_assistant_at"] or ""
        cold = bool(s.get("cold"))
        was = (before or {}).get(sid)
        if closed:
            # Closed since the last tick: its last turn is reported once, if it was not seen.
            if marker and (was is None or was[1] != marker):
                reply = turn.get("text") or s["last_message_preview"] or ""
                report = control.parse_report(reply, loose=True)
                entry = {"sid": sid, "jira": s["meta"]["jira_key"], "closed": True, **_account_of(s)}
                done.append({**entry, "report": report} if report else {**entry, "preview": reply[-300:]})
            continue
        snap[sid] = [status, marker, cold]
        changed = was is None or was[:2] != [status, marker]
        if not (changed or (baseline and status != "idle")):
            continue
        entry: dict = {"sid": sid, "jira": s["meta"]["jira_key"], **_account_of(s)}
        if status == "idle" and not baseline:
            reply = turn.get("text") or s["last_message_preview"] or ""
            report = control.parse_report(reply, loose=True)
            done.append({**entry, "report": report} if report else {**entry, "preview": reply[-300:]})
        elif status in ("waiting_permission", "waiting_question"):
            asked = (s["pending"] or {}).get("text") or (turn.get("waiting") or {}).get("text") or ""
            waiting.append({**entry, "kind": status.removeprefix("waiting_"), "text": asked[:200]})
        elif status == "error":
            flag = {"limit": True} if s.get("limit") else {}
            errors.append({**entry, **flag, "text": (s["last_message_preview"] or "")[:200]})

    if not baseline and snap == before and not done:
        return _dumps({"cursor": since or last})
    number = int(store.get("n") or 0) + 1
    cursor = f"t{number}"
    snaps[cursor] = snap
    kept_last = last if own and last in snaps else cursor
    for old in [name for name in list(snaps)[:-TICK_KEPT] if name != kept_last]:
        del snaps[old]
    path.parent.mkdir(parents=True, exist_ok=True)
    times = {name: at for name, at in times.items() if name in snaps}
    times[cursor] = time.time()
    path.write_text(json.dumps({"n": number, "last": kept_last, "snaps": snaps, "times": times}))

    def group(index: int, value) -> list[str]:
        return sorted(sid for sid, state in snap.items() if state[index] == value)

    def group_before(index: int, value) -> list[str]:
        return sorted(sid for sid, state in (before or {}).items() if state[index] == value)

    out: dict = {"cursor": cursor, "done": done, "waiting": waiting, "errors": errors}
    if baseline:
        out["first"] = True  # nothing to compare with: only what waits, runs or is cold
    for name, index, value in (("running", 0, "running"), ("cold", 2, True)):
        if baseline or group(index, value) != group_before(index, value):
            out[name] = [handle(sid) for sid in group(index, value)]
    return _dumps({k: v for k, v in out.items() if v not in ([], None)})


@mcp.tool()
async def tick(since: str = "") -> str:
    """What changed in the open sessions since the last tick; call it on every wake-up.

    Args:
        since: An earlier cursor, to read from there; 'now' starts a cursor of your own.
            With since, the shared cursor of plain tick() stays where it is.
    """
    return await asyncio.to_thread(_errors(_tick), since)


def _interrupt_session(sid: str) -> str:
    sid = _resolve_sid(sid, "")
    if headless.is_local(sid):
        record = _local_record(sid)
        if headless.status(record) != "running":
            return _dumps({"status": headless.status(record), "was_running": False, "stopped": False})
        stopped = headless.interrupt(record)
        model.audit("interrupt_session", sid, "", "stopped" if stopped else "still_running")
        return _dumps({"status": headless.status(record), "was_running": True, "stopped": stopped})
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
    """Stop the current turn of a session.

    Args:
        sid: Handle, Jira key or session ID.
    """
    return await asyncio.to_thread(_errors(_interrupt_session, "interrupt_session"), sid)


START_VISIBLE_TIMEOUT_S = 45
START_LINK_TRIES = 4


def _start_session(
    cwd: str,
    prompt: str,
    title: str,
    jira_key: str,
    branch: str,
    permission_mode: str,
    model_name: str = "",
    effort: str = "",
    account: str = "",
) -> str:
    config = control.load_config()
    account, spec = headless.pick_account(config, account)
    here = spec["mode"] == "local"
    model_name = model_name or config["default_model"]
    effort = effort or config["default_effort"]
    if model_name not in config["models"] or effort not in config["efforts"]:
        raise ToolError(
            "invalid_argument",
            f"model must be one of {config['models']} and effort one of {config['efforts']}",
            "Leave them out for the defaults.",
        )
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
    raws = [] if here else _raw_sessions()
    running = [
        r
        for r in raws
        if meta.get(r["id"]).get("started_by") == control.STARTED_BY and model.status(r) == "running"
    ]
    running += [r for r in headless.records() if headless.status(headless.refresh(r)) == "running"]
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
    # A place of its own for poll scripts and other temporary files, so they do not go to /tmp.
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-")[:40] or "session"
    scratch = scratch_root() / f"{slug}-{uuid.uuid4().hex[:6]}"
    scratch.mkdir(parents=True, exist_ok=True)
    prompt = (
        f"Scratch directory for temporary files and scripts (use it instead of /tmp): {scratch}\n\n{prompt}"
    )
    worker_flags = None
    if config.get("worker_setup"):
        # The standing rules already say what the scratch directory is for.
        prompt = prompt.replace(
            "Scratch directory for temporary files and scripts (use it instead of /tmp):",
            "Scratch directory:",
            1,
        )
        # A session asked about "this directory" must not take the scratch path for it.
        prompt = f"Working directory: {path}\n{prompt}"
        worker.ensure(config)
        worker_flags = worker.start_flags(config, model_name, effort)
    if here:
        return _start_local(
            config, account, spec, path, prompt, title, jira_key, permission_mode, worker_flags, str(scratch)
        )
    command = control.start_command(config, prompt, title, permission_mode, worker_flags)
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
    stored = {"started_by": control.STARTED_BY, "scratch": str(scratch)}
    if worker_flags:
        stored.update(model=model_name, effort=effort)
    bg_id = control.background_id(f"{done.stdout}\n{done.stderr}")
    if bg_id:
        stored["bg_id"] = bg_id  # what `claude stop` needs when the session is closed
    if jira_key:
        stored["jira_key"] = jira_key
    meta.set(found["id"], stored)
    model.audit("start_session", found["id"], f"{title} in {path} prompt {control.digest(prompt)}", "started")
    # Link the session to its transcript now, so that guard decisions made in it can be logged
    # under its ID from the first command on. The transcript appears with the session's first
    # turn, hence a few tries.
    for _ in range(START_LINK_TRIES):
        linked = _with_retry(lambda c: local_info(c, found["id"], LinkStore(), CursorStore()))
        if (linked or {}).get("transcript"):
            break
        time.sleep(2)
    # Describe the start directory from disk and take the permission mode from what the session
    # was started with; the transcript says nothing useful this early.
    repo = git_info(path)
    start = {"cwd": path, "repo": None, "branch": None, "worktree": None, "repos": []}
    if repo:
        start.update(
            repo=repo["path"],
            branch=repo["branch"],
            worktree=repo["path"] if repo["worktree"] else None,
            repos=[{**repo, "edited": False}],
        )
    out = model.build(found, start, stored)
    out["permission_mode"] = out["permission_mode"] or permission_mode
    if worker_flags:
        differs = _not_applied(found["id"], model_name, effort, permission_mode)
        if differs:
            out["not_applied"] = differs  # the session runs with these instead of what was asked
            model.audit("start_session", found["id"], "", f"not_applied: {differs}")
    return _dumps(out)


LOCAL_START_CHECK_S = 2.0


def _start_local(
    config: dict,
    account: str,
    spec: dict,
    path: str,
    prompt: str,
    title: str,
    jira_key: str,
    permission_mode: str,
    worker_flags: list[str] | None,
    scratch: str,
) -> str:
    """Start a session that runs turn by turn with `claude -p` under the account's login."""
    settings = os.path.expanduser(str(config.get("session_settings_file") or ""))
    flags = worker_flags or (["--settings", settings] if settings else [])
    record = headless.new_record(account, spec, path, title, permission_mode, flags)
    try:
        headless.spawn(config["claude_bin"], record, control.tagged(config, prompt))
    except OSError as e:
        model.audit("start_session", "", f"{title} in {path}", f"launch_failed: {e}")
        raise ToolError(
            "bridge_error", f"Could not run {config['claude_bin']}: {e}", "Is Claude Code installed?"
        ) from e
    stored = {"started_by": control.STARTED_BY, "scratch": scratch}
    if worker_flags:
        stored.update(model=worker_flags[1], effort=worker_flags[3])
    if jira_key:
        stored["jira_key"] = jira_key
    model.MetaStore().set(record["sid"], stored)
    summary = f"{title} in {path} account {account} prompt {control.digest(prompt)}"
    model.audit("start_session", record["sid"], summary, "started")
    time.sleep(LOCAL_START_CHECK_S)  # a start that fails at once (no login, a bad flag) is reported here
    out = _local_object(headless.refresh(record))
    if out["status"] == "error":
        raise ToolError(
            "bridge_error",
            f"The session's first turn failed: {out['last_message_preview']}",
            f"Check 'claude auth status' for account {account} on the Mac.",
        )
    return _dumps(out)


def _not_applied(full_id: str, model_name: str, effort: str, permission_mode: str) -> dict:
    """Compare the session's init event with what it was started with; {} if it cannot be read."""
    is_init = lambda e: e.get("type") == "system" and e.get("subtype") == "init"  # noqa: E731
    try:
        events, _ = _tail(full_id, want=is_init, n=1, budget_s=8.0)
    except Exception:
        return {}
    init = next((e for e in reversed(events) if is_init(e)), None)
    return control.not_applied(init, model_name, effort, permission_mode) if init else {}


def _handoff_session(
    sid: str, prompt: str, model_name: str, effort: str, note: bool, account: str = ""
) -> str:
    if not prompt.strip():
        raise ValueError("prompt is empty")
    full_id = _resolve_sid(sid, "")
    config = control.load_config()
    if headless.is_local(full_id):
        old = _local_object(_local_record(full_id))
        stored = model.MetaStore().get(full_id)
        account = account or old["account"] or ""
    else:
        raw = _with_retry(lambda c: c.get_session(full_id))
        full_id = raw.get("id", full_id)
        local = _with_retry(lambda c: local_info(c, full_id, LinkStore(), CursorStore()))
        stored = model.MetaStore().get(full_id)
        old = model.build(raw, local, stored)
        account = account or headless.remote_account(config)
    headless.pick_account(config, account)  # refuse an unknown account before anything is closed
    cwd = old["worktree"] or old["cwd"]
    if not cwd:
        raise ToolError(
            "not_found", "The directory this session works in is not known.", "Use start_session instead."
        )
    note_file = ""
    if note:
        asked = json.loads(
            _send_message(full_id, HANDOFF_MACRO, True, HANDOFF_NOTE_WAIT_S, False, "", "full")
        )
        report = asked.get("report") or {}
        note_file = str(report.get("file") or "")
        if report.get("state") != "done" or not note_file:
            raise ToolError(
                "handoff_failed",
                f"The session did not report a handoff note (status {asked.get('status')}).",
                "It is still open. Read it, or call again with note: false and the context in the prompt.",
            )
        lead = f"You continue the work of an earlier session. Read its handoff note first: {note_file}"
        prompt = f"{lead}\n\n{prompt}"
    closed = _close_session(full_id, "handed off to a new session")
    mode = old["permission_mode"] if old["permission_mode"] in control.permission_modes(config) else "default"
    try:
        started = json.loads(
            _start_session(
                cwd,
                prompt,
                old["title"],
                old["meta"]["jira_key"] or "",
                "",
                mode,
                model_name or stored.get("model") or "",
                effort or stored.get("effort") or "",
                account,
            )
        )
    except ToolError as e:
        raise ToolError(
            e.code,
            f"The old session is closed but the new one did not start: {e.message}",
            f"Start it with start_session in {cwd}." + (f" Handoff note: {note_file}" if note_file else ""),
        ) from e
    handle = wire.HandleStore().handle if COMPACT else (lambda value: value)
    out = {**started, "replaced": handle(full_id), "note_file": note_file}
    if closed.get("dropped_messages"):
        out["dropped_messages"] = closed["dropped_messages"]
    model.audit(
        "handoff_session",
        full_id,
        f"note={bool(note_file)}",
        f"new={started.get('sid') or started.get('id')}",
    )
    return _dumps(out)


@mcp.tool()
async def handoff_session(
    sid: str, prompt: str, model: str = "", effort: str = "", note: bool = True, account: str = ""
) -> str:
    """Close a session and start a fresh one in its directory: clears context, can change model.

    Args:
        sid: The idle session to replace.
        prompt: The task for the new session.
        model: Default: the old session's.
        effort: Default: the old session's.
        note: Have the old session write a handoff note for the new one first (default true).
        account: Default: the old session's. Another account only on Peter's word.
    """
    return await asyncio.to_thread(
        _errors(_handoff_session, "handoff_session"), sid, prompt, model, effort, note, account
    )


@mcp.tool()
async def start_session(
    cwd: str,
    prompt: str,
    title: str = "",
    jira_key: str = "",
    branch: str = "",
    permission_mode: str = "default",
    model: str = "",
    effort: str = "",
    account: str = "",
) -> str:
    """Start a background Claude Code session in an allowed directory.

    Args:
        cwd: Directory to start in; must be at or below an allowed directory.
        prompt: The first message.
        title: Session name.
        jira_key: Issue key to record.
        branch: Git branch the session should work on.
        permission_mode: 'default', 'acceptEdits', 'plan', or 'auto' if enabled in the configuration.
        model: haiku, sonnet, opus (default) or fable. Cannot be changed after the start.
        effort: low, medium (default), high or xhigh. Cannot be changed after the start.
        account: A configured account (see guide); default: the configured default.
    """
    return await asyncio.to_thread(
        _errors(_start_session, "start_session"),
        cwd,
        prompt,
        title,
        jira_key,
        branch,
        permission_mode,
        model,
        effort,
        account,
    )


GUIDE = """cc-tap guide (read once per conversation).

IDs: every tool takes `sid` as a handle (s7), a Jira key (PC-1001, if exactly one open
session works on it) or the full session ID. Results name sessions by handle in `id`.
Results are shortened: empty and default fields are left out (no `pending` = nothing
pending, no `worker_alive` = as the status implies), paths start at ~ or at the repo (./x),
times are UTC to the minute, lists come as {cols, rows}; a column appears only when some
row has a value for it.

Statuses: running, idle, waiting_question, waiting_permission (both wait for Peter),
error, offline (no process: Peter must resume it), archived (closed).

Tables: board (key `board`) has one row per open session: jira, stage (what set_meta
stored), status, title (cut at 40 characters, marked with …), id, and when they apply
pending (what the session waits for), mr, bypass (runs without permission prompts), account.
list_sessions has the same plus repo, branch and last (time of the last activity); its
`fields` argument picks columns, e.g. ["id","status","mr","model","effort","preview"].
get_session gives everything about one session: model, meta.model and meta.effort (what it
was started with; empty for sessions not started through cc-tap), context_usage, report.

Daily loop: tick on every wake-up; board only for a full overview; send_message with
wait=true to give work and get the turn's result; wait_any to wait for sessions working
(through_permission=true keeps waiting while one waits for Peter); read_session for what a
session said (since_event_id for only the new part). Do not poll with list_sessions.

tick remembers where you were: pass nothing. It returns done (turns that ended; only the
latest turn of each session; closed: true if the session was closed meanwhile), waiting,
errors, and running / cold only when those sets changed; only the cursor when nothing
changed. cold = idle longer than the cache lifetime (1 h): the next message to that session
re-reads its whole context at full price, so close it or hand its work to a new session
unless the context is still needed. `since` takes one of the last 20 cursors. If another
conversation of Peter's is the main orchestrator, do not take its turns: start with
tick(since="now") and pass your own cursor from then on.

Waiting for Peter: a session in waiting_permission or waiting_question stays there until
Peter answers in Claude Code. interrupt_session does not clear it and cc-tap cannot answer
it: tell Peter which session and what it asks, then wait_any with through_permission=true.

Turn results: status idle does not mean the request was carried out. Check tools_blocked
and permission_denied; with empty tools_used read the response. After a blocked or denied
command do not ask for it again another way: tell Peter.

Reports: a worker session ends its turn with the line `R: STATE | key=value | sentence`.
send_message, wait_any and get_session return it parsed as `report` {state, text, and any
of mr, branch, pipeline, qa, stg, file, next}; state is done, partial, blocked, need_peter
or failed; text can be missing. When there is a report the prose is left out: pass
detail='full' to send_message or wait_any, or use read_session, to see it. A reply without
a report line comes back as `response`, cut at 600 characters (response_cut).

Starting: start_session(cwd, prompt, title, model, effort, ...) works only in these
directories and below: {dirs}. Model and effort cannot be changed later: haiku/low for
reads, status checks and QA deploys; sonnet/medium for review fixes and small changes from
a finished spec; opus/medium (default) for implementation; fable/high for specs, analysis
and hard defects. Efforts: low, medium, high, xhigh.

{accounts}Macros: a message starting with '/' is sent without the sender tag, so a worker's skill
can be called by name: /cc-tap-worker:<name> <arguments>. Available: {macros}.
Built-in commands (/compact, /clear, /model, /effort) do not run when sent this way.

Standing rules (merge, production, scratch files) are in every worker's instructions
already; do not repeat them in messages. So are the environment notes: where QA, logs,
credentials and Jira are reached. When a report carries stale=, or Peter gives a new fact
about the environment, record it with note_env(section, text) so the next session knows;
running sessions keep what they started with. Notes say where a secret is kept, never its
value. A report with jira=<file> means the session could not post to Jira: post the
comment from that file yourself. Write to sessions in English; write to Peter in
his language.

Limits that hold whatever you send: production deploys and merges are Peter's; cc-tap has
no tool to approve a permission prompt.

Context: `ctx` is a session's context in thousands of tokens and `ctx_pct` its share of the
window; worker sessions compact themselves at 200k, so their window reads 200k. `cold` marks
an idle session past the cache lifetime. handoff_session(sid, prompt, model, effort, note) closes a session
and starts a fresh one in the same directory: after a ticket is done and the next one is
unrelated use note=false; to continue long work with a clean context keep note=true (the
old session writes a handoff note first). It is also the only way to change model or effort.

Ending work: close_session for idle, offline or error sessions (interrupt_session first if
one is running). It returns the messages the session never read in dropped_messages.
"""

DEBUG_TOOLS = ("list_sessions_raw", "get_session_events", "probe_events")
# Kept as functions, no longer offered: close_session and wait_any take one ID or several.
MERGED_TOOLS = ("close_sessions", "wait_session")


def hidden_tools(config: dict) -> list[str]:
    """Tools left out of what the server offers, to keep its description short."""
    hidden = list(MERGED_TOOLS)
    if not config.get("debug_tools"):
        hidden += DEBUG_TOOLS
    return hidden


def _note_env(section: str, text: str) -> str:
    config = control.load_config()
    try:
        outcome = worker.set_note(config, section, text)
    except ValueError as e:
        model.audit("note_env", "", f"{section} {control.digest(text)}", f"refused: {e}")
        raise ToolError(
            "invalid_argument", f"Not saved: {e}.", "Shorten it, or name where the secret is kept instead."
        ) from e
    model.audit("note_env", "", f"{section} {control.digest(text)}", outcome)
    notes, _ = worker.read_notes(config)
    return _dumps(
        {
            "section": section,
            "result": outcome,
            "bytes": len(notes.encode()),
            "limit": worker.notes_limit(config),
        }
    )


@mcp.tool()
async def note_env(section: str, text: str) -> str:
    """Set one section of the environment notes that every new worker session is told.

    Args:
        section: Heading of the section, e.g. 'Logs'. Created if missing.
        text: The section's new content: facts and where secrets are kept, never their values.
            Empty removes the section.
    """
    return await asyncio.to_thread(_errors(_note_env, "note_env"), section, text)


ACCOUNTS_GUIDE = """Accounts: {listed}; default {default}. start_session(account=...) picks one.
A session of a `claude -p` account (sid local_...) runs one process per message and nothing in
between. It differs in three ways. It can never wait for Peter: a tool call that needs approval
is refused and the turn goes on (`permission_denied` in the result), so it reports need_peter
instead. It takes one message at a time: sending during a turn gives `busy`. wait_any takes
either these sessions or Remote Control ones, not both in one call; tick shows all.
When a usage limit ends a turn, the result and tick carry `limit: true`. Tell Peter. Only on
his word, move the work with handoff_session(sid, prompt, account=<other>, note=false) (a
session at its limit cannot write a note, so put the context in the prompt). Never change
the account on your own.

"""


@mcp.tool()
def guide() -> str:
    """How to use these tools; read once per conversation."""
    config = control.load_config()
    macros = ", ".join(sorted(worker.macro_names())) or "none installed"
    dirs = ", ".join(str(d) for d in config.get("allowed_dirs", []))
    known = headless.accounts(config)
    accounts = ""
    if known:
        kinds = {"local": "claude -p", "remote": "Remote Control"}
        listed = ", ".join(f"{name} ({kinds[spec['mode']]})" for name, spec in known.items())
        accounts = ACCOUNTS_GUIDE.format(listed=listed, default=config.get("default_account") or "none")
    return GUIDE.replace("{dirs}", dirs).replace("{macros}", macros).replace("{accounts}", accounts)


def main():
    parser = argparse.ArgumentParser(description="cc-tap: MCP server for Claude Code sessions")
    parser.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
        help="MCP transport",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["setup"],
        help="setup: write the worker set-up (settings, reply style, macros) and exit",
    )
    args = parser.parse_args()

    global COMPACT
    config = control.load_config()
    if args.command == "setup":
        changed = worker.build(config)
        print(f"worker set-up in {worker.worker_dir()}")
        for name in changed:
            print(f"  wrote {name}")
        print(f"standing rules: {worker.rules_path()}")
        print(f"macros: {worker.macros_dir()} ({len(worker._macros())} found)")
        notes, warnings = worker.read_notes(config)
        print(f"environment notes: {worker.notes_path(config)} ({len(notes.encode())} bytes loaded)")
        for warning in warnings:
            print(f"  WARNING: {warning}")
        return
    COMPACT = bool(config.get("compact_results"))
    remove = getattr(mcp, "remove_tool", None)  # absent in older versions of the MCP library
    for name in hidden_tools(config) if remove else []:
        remove(name)
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
