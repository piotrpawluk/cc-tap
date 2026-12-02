"""Tests for MCP tool argument handling."""

import asyncio
import json

import pytest

from cc_tap import server

SID = "session_01KfYqc1hzxuRoQ3rp4b4aGm"
RAW = {
    "data": [
        {
            "id": SID,
            "title": "Infra work",
            "session_status": "idle",
            "session_context": {"cwd": "/w/infra", "mcp_config": {"big": 1}},
            "external_metadata": {"permission_mode_device_proof": "x", "usage": {"cost_usd": 1}},
        },
        {"id": "session_01KfYqc1hzxuRoQ3rp4b4aGn", "session_status": "archived"},
    ],
    "has_more": False,
}


class FakeClient:
    def __init__(self):
        self.seen = []

    def get_events(self, session_id, limit=1000):
        self.seen.append(session_id)
        return []

    def get_events_with_info(self, session_id):
        self.seen.append(session_id)
        events = [
            {"uuid": "1", "type": "system", "subtype": "init", "cwd": "/w/infra"},
            {"uuid": "2", "type": "system", "subtype": "task_updated"},
            {"uuid": "3", "type": "assistant"},
        ]
        return events, {"pages": 1, "complete": True, "stopped": "end", "count": 3}

    def get_events_page(self, session_id, params=None):
        self.params = params
        return {"data": [{"uuid": "1", "type": "user", "created_at": "t1"}], "has_more": True, "last_id": "1"}

    def get_session(self, session_id):
        self.seen.append(session_id)
        return {"id": session_id}

    def list_sessions_raw(self):
        return RAW


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(server, "_get_client", lambda: client)
    return client


def call(name, args):
    return asyncio.run(server.mcp.call_tool(name, args))


def text(result):
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text


@pytest.mark.parametrize("param", ["sid", "session_id"])
@pytest.mark.parametrize("tool", ["get_session_info", "read_session", "get_session_events"])
def test_session_id_accepted_under_both_names(fake, tool, param):
    call(tool, {param: SID})
    assert fake.seen == [SID]


def test_missing_session_id_names_sid_in_error(fake):
    with pytest.raises(Exception, match="sid"):
        call("read_session", {"last_n": 5})


def test_no_tool_requires_session_id():
    for tool in asyncio.run(server.mcp.list_tools()):
        assert "session_id" not in tool.inputSchema.get("required", [])


def test_list_sessions_raw_returns_unprocessed_objects(fake):
    out = json.loads(text(call("list_sessions", {"raw": True, "full": True})))
    assert out["sessions"] == RAW["data"]
    assert out["api_page"] == {"has_more": False, "count": 2}


def test_list_sessions_raw_omits_bulky_and_sensitive_fields_by_default(fake):
    first = json.loads(text(call("list_sessions", {"raw": True})))["sessions"][0]
    assert first["session_context"] == {"cwd": "/w/infra", "mcp_config": "<omitted>"}
    assert first["external_metadata"] == {
        "permission_mode_device_proof": "<omitted>",
        "usage": {"cost_usd": 1},
    }


def test_list_sessions_raw_query_matches_title_or_id(fake):
    by_title = json.loads(text(call("list_sessions", {"raw": True, "query": "infra"})))
    by_id = json.loads(text(call("list_sessions", {"raw": True, "query": "4aGn"})))
    assert [s["id"] for s in by_title["sessions"]] == [SID]
    assert [s["id"] for s in by_id["sessions"]] == ["session_01KfYqc1hzxuRoQ3rp4b4aGn"]


def test_list_sessions_raw_applies_filter_and_limit(fake):
    out = json.loads(text(call("list_sessions", {"raw": True, "status_filter": "active", "limit": 1})))
    assert out["matched"] == 1
    assert [s["id"] for s in out["sessions"]] == [SID]


def test_get_session_events_filters_by_subtype_and_reports_history(fake):
    out = json.loads(
        text(call("get_session_events", {"sid": SID, "event_types": "system", "subtypes": "init"}))
    )
    assert [e["uuid"] for e in out["events"]] == ["1"]
    assert out["history"]["complete"] is True


def test_probe_events_passes_params_and_hides_content(fake):
    out = json.loads(text(call("probe_events", {"sid": SID, "params": "limit=5&after_id=abc"})))
    assert fake.params == {"limit": "5", "after_id": "abc"}
    assert out[0]["envelope"] == {"has_more": True, "last_id": "1"}
    assert out[0]["first"] == {"uuid": "1", "type": "user", "subtype": None, "created_at": "t1"}


def test_probe_events_runs_several_variants(fake):
    out = json.loads(text(call("probe_events", {"sid": SID, "params": "limit=3; limit=3&order=desc"})))
    assert [v["sent_params"] for v in out] == [{"limit": "3"}, {"limit": "3", "order": "desc"}]


def test_read_session_warns_when_history_is_incomplete(fake, monkeypatch):
    events = [
        {"uuid": "9", "type": "assistant", "created_at": "2026-10-23T13:49:08Z", "message": {"content": "hi"}}
    ]
    info = {"pages": 50, "complete": False, "stopped": "max_pages", "count": 1}
    monkeypatch.setattr(fake, "get_events_with_info", lambda sid: (events, info))
    out = text(call("read_session", {"sid": SID}))
    assert "INCOMPLETE" in out
    assert "[ASSISTANT 2026-10-23T13:49:08Z] hi" in out
