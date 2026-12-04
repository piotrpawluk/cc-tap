"""HTTP client for the Claude Code Remote session API."""

import re
import uuid
from dataclasses import dataclass

import requests

API_BASE_URL = "https://api.anthropic.com"
CCR_BETA = "ccr-byoc-2025-07-29"
EVENTS_PAGE_SIZE = 1000
MAX_EVENT_PAGES = 50

_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,128}$")


@dataclass
class CCRSession:
    """A Claude Code Remote session."""

    id: str
    title: str
    status: str
    connection_status: str
    created_at: str
    updated_at: str

    @property
    def session_id(self) -> str:
        return self.id if self.id.startswith("session_") else f"session_{self.id}"

    @property
    def cse_id(self) -> str:
        raw = self.id.replace("session_", "").replace("cse_", "")
        return f"cse_{raw}"


class CCRClient:
    """Client for the Claude Code Remote session API.

    Talks to api.anthropic.com using OAuth Bearer tokens.
    """

    def __init__(self, access_token: str, org_uuid: str, timeout: tuple[int, int] = (5, 30)):
        self.org_uuid = org_uuid
        self.client_id = str(uuid.uuid4())
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": CCR_BETA,
                "x-organization-uuid": org_uuid,
            }
        )

    def _validate_id(self, session_id: str) -> str:
        """Strip known prefixes and validate the raw ID format."""
        raw = session_id.replace("session_", "").replace("cse_", "")
        if not _SESSION_ID_RE.match(raw):
            msg = f"Invalid session_id: {session_id!r}"
            raise ValueError(msg)
        return raw

    def _sid(self, session_id: str) -> str:
        return f"session_{self._validate_id(session_id)}"

    def _cse(self, session_id: str) -> str:
        return f"cse_{self._validate_id(session_id)}"

    def list_sessions_raw(self) -> dict:
        """Return the unprocessed response of the session list endpoint."""
        resp = self.http.get(f"{API_BASE_URL}/v1/sessions", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_sessions(self) -> list[CCRSession]:
        """List all remote sessions."""
        return [
            CCRSession(
                id=s["id"],
                title=s.get("title") or "Untitled",
                status=s.get("session_status", "unknown"),
                connection_status=s.get("connection_status", "unknown"),
                created_at=s.get("created_at", ""),
                updated_at=s.get("updated_at", ""),
            )
            for s in self.list_sessions_raw().get("data", [])
        ]

    def get_session(self, session_id: str) -> dict:
        """Get a single session's details."""
        resp = self.http.get(f"{API_BASE_URL}/v1/sessions/{self._sid(session_id)}", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def get_events_page(self, session_id: str, params: dict | None = None) -> dict:
        """Return one unprocessed page of the events endpoint."""
        resp = self.http.get(
            f"{API_BASE_URL}/v1/sessions/{self._sid(session_id)}/events",
            params={"limit": EVENTS_PAGE_SIZE, **(params or {})},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def get_events_with_info(
        self, session_id: str, max_pages: int = MAX_EVENT_PAGES
    ) -> tuple[list[dict], dict]:
        """Get the whole history of a session, oldest first, following pagination.

        The endpoint returns the oldest events first, so a long session needs several
        pages before its recent tail is reached. The cursor parameter (`after_id`) is
        an assumption about an undocumented API: if a page brings nothing new, the
        cursor was ignored and reading stops with `complete` set to false.
        """
        events: list[dict] = []
        seen: set[str] = set()
        cursor = ""
        pages = 0
        complete = False
        stopped = "max_pages"
        while pages < max_pages:
            page = self.get_events_page(session_id, {"after_id": cursor} if cursor else None)
            pages += 1
            fresh = [e for e in page.get("data", []) if e.get("uuid") not in seen]
            if cursor and not fresh:
                stopped = "cursor_ignored"
                break
            events.extend(fresh)
            seen.update(e["uuid"] for e in fresh if e.get("uuid"))
            if not page.get("has_more"):
                complete = True
                stopped = "end"
                break
            cursor = page.get("last_id") or ""
            if not cursor:
                stopped = "no_cursor"
                break
        return events, {"pages": pages, "complete": complete, "stopped": stopped, "count": len(events)}

    def get_events(self, session_id: str) -> list[dict]:
        """Get conversation history for a session."""
        return self.get_events_with_info(session_id)[0]

    def send_presence(self, session_id: str) -> int:
        """Send client presence heartbeat. Returns seconds until next heartbeat."""
        resp = self.http.post(
            f"{API_BASE_URL}/v1/code/sessions/{self._cse(session_id)}/client/presence",
            json={"client_id": self.client_id},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json().get("refresh_after_seconds", 20)

    def _post_events(self, session_id: str, events: list[dict]) -> dict:
        resp = self.http.post(
            f"{API_BASE_URL}/v1/sessions/{self._sid(session_id)}/events",
            json={"events": events},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    def send_message(self, session_id: str, message: str, message_uuid: str | None = None) -> dict:
        """Send a user message to a session."""
        event = {
            "type": "user",
            "uuid": message_uuid or str(uuid.uuid4()),
            "session_id": self._sid(session_id),
            "parent_tool_use_id": None,
            "message": {"role": "user", "content": message},
        }
        return self._post_events(session_id, [event])

    def archive_session(self, session_id: str) -> dict:
        """Archive a session, so it no longer shows as open in the Claude apps.

        The endpoint is the one the session list's own archive action is believed to use; it
        is not documented. Callers must be ready for it to be refused.
        """
        resp = self.http.post(
            f"{API_BASE_URL}/v1/sessions/{self._sid(session_id)}/archive", json={}, timeout=self.timeout
        )
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def send_interrupt(self, session_id: str) -> dict:
        """Ask a session to stop its current turn.

        Posts the SDK's interrupt control request over HTTP. Whether the session runtime
        picks it up from this channel is not confirmed; callers must check the status after.
        """
        event = {
            "type": "control_request",
            "request_id": str(uuid.uuid4()),
            "session_id": self._sid(session_id),
            "request": {"subtype": "interrupt"},
        }
        return self._post_events(session_id, [event])


def extract_text(content) -> str:
    """Extract all text from a message content field."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts)
    return ""
