"""MCP server exposing Claude Code session tools."""

import argparse
import json
import logging
import re
import threading
import time

import requests as req_lib
from mcp.server.fastmcp import FastMCP

from cc_tap.auth import load_oauth_token, load_org_uuid
from cc_tap.client import CCRClient, extract_text
from cc_tap.local import LinkStore, local_info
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


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
BEFORE_TIME_MAX_PAGES = 40
BEFORE_ID_MAX_PAGES = 5


def _conversation(session_id: str, n: int, before: str) -> tuple[list[dict], dict]:
    """The n most recent events with something to show, optionally only those before a point.

    `before` is an event ID (cheap: read directly) or an ISO date/time (the history is
    walked backwards from its end until that time is reached).
    """
    shown = lambda e: _render(e) is not None  # noqa: E731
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


@mcp.tool()
def list_sessions(
    status_filter: str = "", raw: bool = False, limit: int = 10, query: str = "", full: bool = False
) -> str:
    """List all Claude Code sessions.

    Args:
        status_filter: Optional filter — 'active' (non-archived), 'running', 'idle', or '' for all.
        raw: If true, return the unprocessed session objects from the API as JSON.
        limit: With raw, the maximum number of session objects to return (default 10, 0 for all).
        query: With raw, keep only sessions whose ID or title contains this text (case-insensitive).
        full: With raw, keep bulky and sensitive fields (mcp_config, device proof) instead of omitting them.
    """
    if raw:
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
            {"matched": len(data), "returned": len(shown), "api_page": api_page, "sessions": shown},
            indent=2,
            default=str,
        )

    sessions = _with_retry(lambda c: c.list_sessions())
    sessions = [s for s in sessions if _matches_status(s.status, status_filter)]

    lines = [f"Found {len(sessions)} session(s):\n"]
    for s in sessions[:30]:
        lines.append(f"- [{s.status}] {s.title}  (id: {s.id})")
    if len(sessions) > 30:
        lines.append(f"  ... and {len(sessions) - 30} more")
    return redact_text("\n".join(lines))


@mcp.tool()
def get_session_info(sid: str = "", session_id: str = "") -> str:
    """Get details about a specific Claude Code session.

    For a local (Remote Control) session the result gains a 'local' block with the working
    directory, git branch and worktree, read from the session's transcript on this machine.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
    """
    session_id = _resolve_sid(sid, session_id)
    s = _slim(_with_retry(lambda c: c.get_session(session_id)))
    if s.get("environment_kind") == "bridge":
        created_at = s.get("created_at", "")
        s["local"] = _with_retry(
            lambda c: local_info(c, session_id, LinkStore(), CursorStore(), created_at=created_at)
        )
    return _dumps(s, indent=2)


@mcp.tool()
def read_session(
    sid: str = "", session_id: str = "", last_n: int = 20, before: str = "", max_chars: int = 8000
) -> str:
    """Read recent conversation from a Claude Code session.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        last_n: Number of recent events to return (default 20). Only events with something to
            show count: messages with text, and results that carry a cost, token usage or an error.
        before: Read events older than this point instead of the newest ones. Either an event ID
            (as given in 'older events' of a previous result) or an ISO date/time such as
            '2026-11-05' or '2026-11-04T20:00'.
        max_chars: Hard upper bound on the size of the conversation text, not counting the few
            header lines (default 8000). The newest events are kept; the result says how many
            older ones were left out.
    """
    session_id = _resolve_sid(sid, session_id)
    before = before.strip()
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
    sid: str = "", session_id: str = "", event_types: str = "", last_n: int = 50, subtypes: str = ""
) -> str:
    """Get raw events from a session, optionally filtered by type.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        event_types: Comma-separated types to filter (e.g. 'user,assistant'). Empty for all.
        last_n: Number of recent events to return (default 50). Only the recent end of the
            session is searched (a few thousand events), not its whole history.
        subtypes: Comma-separated subtypes to filter (e.g. 'init'). Empty for all.
    """
    session_id = _resolve_sid(sid, session_id)
    type_set = {t.strip() for t in event_types.split(",")} if event_types else None
    subtype_set = {t.strip() for t in subtypes.split(",")} if subtypes else None

    def want(event: dict) -> bool:
        return (type_set is None or event.get("type") in type_set) and (
            subtype_set is None or event.get("subtype") in subtype_set
        )

    events, info = _tail(session_id, want=want, n=last_n)
    matching = [e for e in events if want(e)]
    return _dumps(
        {"history": info, "searched_events": len(events), "events": matching[-last_n:]}, indent=2, default=str
    )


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


@mcp.tool()
def send_message(message: str, sid: str = "", session_id: str = "") -> str:
    """Send a message to a Claude Code session.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        message: The message text to send.
    """
    session_id = _resolve_sid(sid, session_id)
    result = _with_retry(lambda c: c.send_message(session_id, message))
    return _dumps(result, indent=2)


@mcp.tool()
def send_and_wait(
    message: str, sid: str = "", session_id: str = "", timeout: int = 120, poll_interval: float = 1.5
) -> str:
    """Send a message to a Claude Code session and wait for the full response.

    Polls until the session produces a result event (turn complete), then returns
    the assistant's response. Use this when you need the other session's answer.

    Args:
        sid: The session ID (with or without 'session_' prefix).
        session_id: Deprecated alias of sid.
        message: The message text to send.
        timeout: Max seconds to wait for a response (default 120).
        poll_interval: Seconds between polls (default 1.5).
    """
    session_id = _resolve_sid(sid, session_id)
    tail, info = _tail(session_id, n=1)
    if not info["complete"]:
        return _dumps({"status": "not_sent", "message": _incomplete_note(info)}, indent=2)
    cursor = tail[-1].get("uuid", "") if tail else ""
    seen = {cursor}

    _with_retry(lambda c: c.send_message(session_id, message))
    client = _get_client()
    client.send_presence(session_id)

    deadline = time.time() + timeout
    collected_text: list[str] = []

    while time.time() < deadline:
        time.sleep(poll_interval)
        page = client.get_events_page(session_id, {"after_id": cursor} if cursor else None)
        new_events = [e for e in page.get("data", []) if e.get("uuid") not in seen]
        if not new_events:
            continue
        seen.update(e.get("uuid") for e in new_events)
        cursor = new_events[-1].get("uuid") or cursor

        tool_requests: list[dict] = []

        for ev in new_events:
            if ev["type"] == "assistant":
                text = extract_text(ev.get("message", {}).get("content", []))
                if text:
                    collected_text.append(text)
            elif ev["type"] == "control_request":
                req = ev.get("request", {})
                tool_requests.append(
                    {
                        "tool_name": req.get("tool_name", "?"),
                        "description": req.get("description", ""),
                        "request_id": req.get("tool_use_id") or ev.get("request_id", ""),
                        "input": req.get("input", {}),
                    }
                )
            elif ev["type"] == "result":
                result: dict = {"status": "complete", "response": "\n\n".join(collected_text)}
                cost = ev.get("total_cost_usd", 0)
                if cost:
                    result["cost_usd"] = cost
                return _dumps(result, indent=2)

        if tool_requests:
            return _dumps(
                {
                    "status": "waiting_for_tool_approval",
                    "response_so_far": "\n\n".join(collected_text),
                    "pending_tool_requests": tool_requests,
                },
                indent=2,
            )

    return _dumps(
        {
            "status": "timeout",
            "response_so_far": "\n\n".join(collected_text),
            "message": f"No result event within {timeout}s. Session may still be processing.",
        },
        indent=2,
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
