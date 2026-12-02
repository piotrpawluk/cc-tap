"""Tests for the CCR client."""

from cc_tap.client import CCRClient, CCRSession, extract_text


class TestExtractText:
    def test_string_content(self):
        assert extract_text("hello") == "hello"

    def test_empty_string(self):
        assert extract_text("") == ""

    def test_content_blocks(self):
        content = [
            {"type": "text", "text": "hello"},
            {"type": "text", "text": "world"},
        ]
        assert extract_text(content) == "hello\nworld"

    def test_mixed_blocks(self):
        content = [
            {"type": "thinking", "thinking": "..."},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "name": "bash"},
        ]
        assert extract_text(content) == "hello"

    def test_empty_list(self):
        assert extract_text([]) == ""

    def test_none(self):
        assert extract_text(None) == ""


class TestCCRSession:
    def test_session_id_with_prefix(self):
        s = CCRSession(
            id="session_abc",
            title="",
            status="",
            connection_status="",
            created_at="",
            updated_at="",
        )
        assert s.session_id == "session_abc"

    def test_session_id_without_prefix(self):
        s = CCRSession(id="abc", title="", status="", connection_status="", created_at="", updated_at="")
        assert s.session_id == "session_abc"

    def test_cse_id(self):
        s = CCRSession(
            id="session_abc",
            title="",
            status="",
            connection_status="",
            created_at="",
            updated_at="",
        )
        assert s.cse_id == "cse_abc"


SID = "session_01KfYqc1hzxuRoQ3rp4b4aGm"


def paged_client(pages, honour_cursor=True):
    """Client whose events endpoint serves the given pages, keyed by after_id."""
    client = CCRClient(access_token="t", org_uuid="o")  # noqa: S106
    calls = []

    def fake_page(session_id, params=None):
        cursor = (params or {}).get("after_id", "")
        calls.append(cursor)
        index = [p["after"] for p in pages].index(cursor) if honour_cursor else 0
        data = [{"uuid": u, "type": "user"} for u in pages[index]["uuids"]]
        return {"data": data, "has_more": index < len(pages) - 1, "last_id": data[-1]["uuid"]}

    client.get_events_page = fake_page
    return client, calls


class TestEventPagination:
    PAGES = (
        {"after": "", "uuids": ["a", "b"]},
        {"after": "b", "uuids": ["c", "d"]},
        {"after": "d", "uuids": ["e"]},
    )

    def test_follows_has_more_to_the_end(self):
        client, calls = paged_client(self.PAGES)
        events, info = client.get_events_with_info(SID)
        assert [e["uuid"] for e in events] == ["a", "b", "c", "d", "e"]
        assert calls == ["", "b", "d"]
        assert info == {"pages": 3, "complete": True, "stopped": "end", "count": 5}

    def test_stops_when_cursor_is_ignored(self):
        client, _ = paged_client(self.PAGES, honour_cursor=False)
        events, info = client.get_events_with_info(SID)
        assert [e["uuid"] for e in events] == ["a", "b"]
        assert info["complete"] is False
        assert info["stopped"] == "cursor_ignored"

    def test_stops_at_page_cap(self):
        client, _ = paged_client(self.PAGES)
        _, info = client.get_events_with_info(SID, max_pages=2)
        assert info == {"pages": 2, "complete": False, "stopped": "max_pages", "count": 4}
