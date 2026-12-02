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
        self.tail_events = [
            {"uuid": "1", "type": "system", "subtype": "init", "cwd": "/w/infra"},
            {"uuid": "2", "type": "system", "subtype": "task_updated"},
            {
                "uuid": "3",
                "type": "assistant",
                "created_at": "2026-10-23T13:49:08Z",
                "message": {"content": "hi"},
            },
        ]
        self.tail_info = {"complete": True, "stopped": "end", "forward_events": 3, "newest_event_at": "t3"}

    def get_events(self, session_id, limit=1000):
        self.seen.append(session_id)
        return []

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

    def tail(session_id, want=None, n=50):
        client.seen.append(session_id)
        return client.tail_events, client.tail_info

    monkeypatch.setattr(server, "_tail", tail)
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


def test_read_session_warns_when_history_is_incomplete(fake):
    fake.tail_info = {"complete": False, "stopped": "budget", "forward_events": 3, "newest_event_at": "t3"}
    out = text(call("read_session", {"sid": SID}))
    assert "INCOMPLETE" in out
    assert "[ASSISTANT 2026-10-23T13:49:08Z] hi" in out


def test_send_and_wait_does_not_send_before_history_is_caught_up(fake):
    fake.tail_info = {"complete": False, "stopped": "budget", "forward_events": 3, "newest_event_at": "t3"}
    out = json.loads(text(call("send_and_wait", {"sid": SID, "message": "go"})))
    assert out["status"] == "not_sent"
    assert not hasattr(fake, "sent")


def test_send_and_wait_polls_after_the_last_known_event(fake, monkeypatch):
    polled = []

    def page(session_id, params=None):
        polled.append(params)
        new = [
            {"uuid": "3", "type": "assistant", "message": {"content": "old"}},
            {"uuid": "4", "type": "assistant", "message": {"content": "answer"}},
            {"uuid": "5", "type": "result"},
        ]
        return {"data": new, "has_more": False}

    monkeypatch.setattr(fake, "get_events_page", page)
    monkeypatch.setattr(fake, "send_message", lambda sid, msg: {}, raising=False)
    monkeypatch.setattr(fake, "send_presence", lambda sid: 20, raising=False)
    out = json.loads(text(call("send_and_wait", {"sid": SID, "message": "go", "poll_interval": 0})))
    assert polled == [{"after_id": "3"}]
    assert out == {"status": "complete", "response": "answer"}


def test_read_session_masks_secrets_and_skips_empty_events(fake):
    fake.tail_events = [
        {
            "uuid": "1",
            "type": "user",
            "created_at": "t1",
            "message": {"content": "creds: password: Hunter2! ok"},
        },
        {"uuid": "2", "type": "result"},
        {
            "uuid": "3",
            "type": "assistant",
            "created_at": "t3",
            "message": {"content": [{"type": "thinking"}]},
        },
        {"uuid": "4", "type": "result", "created_at": "t4", "is_error": True},
    ]
    out = text(call("read_session", {"sid": SID, "last_n": 2}))
    assert "Hunter2!" not in out
    assert "[USER t1] creds: password: ***REDACTED*** ok" in out
    assert "[RESULT ERROR t4]" in out
    assert out.count("[RESULT") == 1


def test_get_session_events_masks_secrets(fake):
    fake.tail_events = [
        {"uuid": "1", "type": "user", "message": {"content": "glpat-" + "AbCdEf0123456789xyz_"}}
    ]
    out = text(call("get_session_events", {"sid": SID}))
    assert "glpat-" not in out
    assert json.loads(out)["events"][0]["message"]["content"] == "***REDACTED***"


def message(i, role="assistant", text=None):
    return {
        "uuid": f"00000000-0000-0000-0000-{i:012d}",
        "type": role,
        "created_at": f"2026-11-{i:02d}T10:00:00.000000Z",
        "message": {"content": text or f"message {i}"},
    }


def test_read_session_never_masks_its_own_labels(fake):
    fake.tail_events = [message(4, "user", "the login page is broken"), message(5, "user", "check now")]
    out = text(call("read_session", {"sid": SID}))
    assert "[USER 2026-11-04T10:00:00.000000Z] the login page is broken" in out
    assert "[USER 2026-11-05T10:00:00.000000Z] check now" in out
    assert "REDACTED" not in out


def test_read_session_respects_max_chars_and_says_what_was_left_out(fake):
    fake.tail_events = [message(i, text="x" * 500) for i in range(1, 11)]
    out = text(call("read_session", {"sid": SID, "last_n": 10, "max_chars": 1200}))
    body = out.split("\n\n", 1)[1]
    assert len(body) <= 1200
    assert "TRUNCATED to max_chars=1200" in out
    assert "2026-11-10T10:00" in out
    assert "2026-11-01T10:00" not in out
    assert "Older events: call again with before=00000000-0000-0000-0000-0000000000" in out


class History:
    """Events endpoint over a fixed list, three events per page."""

    def __init__(self, events):
        self.events = events
        self.calls = []

    def get_events_page(self, session_id, params=None):
        params = params or {}
        self.calls.append(params)
        ids = [e["uuid"] for e in self.events]
        if "before_id" in params:
            end = ids.index(params["before_id"])
            return {"data": self.events[max(0, end - 3) : end], "has_more": end > 3}
        start = ids.index(params["after_id"]) + 1 if "after_id" in params else 0
        return {"data": self.events[start : start + 3], "has_more": start + 3 < len(self.events)}


@pytest.fixture
def history(monkeypatch, tmp_path):
    api = History([message(i) for i in range(1, 21)])
    monkeypatch.setattr(server, "_get_client", lambda: api)
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    return api


def test_read_session_before_a_date_returns_only_older_events(history):
    out = text(call("read_session", {"sid": SID, "last_n": 2, "before": "2026-11-05"}))
    assert "message 3" in out
    assert "message 4" in out
    assert "message 5" not in out
    assert "message 2\n" not in out + "\n"
    assert "Showing 2 conversation events (before 2026-11-05)" in out


def test_read_session_before_an_event_id_reads_directly(history):
    anchor = "00000000-0000-0000-0000-000000000010"
    out = text(call("read_session", {"sid": SID, "last_n": 2, "before": anchor}))
    assert history.calls[0] == {"before_id": anchor}
    assert "message 8" in out
    assert "message 9" in out
    assert "message 10" not in out


@pytest.mark.parametrize("max_chars", [50, 199, 200, 700, 1001, 1200, 4999, 8000])
@pytest.mark.parametrize("sizes", [[500] * 10, [4000, 30, 4000], [9000], [10, 10, 10], [250, 7790]])
def test_fit_never_exceeds_max_chars(max_chars, sizes):
    lines = ["m" * size for size in sizes]
    kept, dropped = server._fit(lines, max_chars)
    assert len(server.SEPARATOR.join(kept)) <= max(max_chars, len("… [message cut, 9000 chars in total]"))
    assert kept
    assert dropped == len(lines) - len(kept)
    assert kept[-1][:10] == lines[-1][:10]


@pytest.mark.parametrize("stamp", ["2026-11-11T09:58:03.120001Z", "2026-11-16T16:57:31.888988Z"])
@pytest.mark.parametrize("body", ["check now", "done", "logged in", "login works, creds are fine"])
def test_labels_keep_their_timestamp_whatever_the_text_says(fake, stamp, body):
    fake.tail_events = [
        {"uuid": "1", "type": "user", "created_at": stamp, "message": {"content": "password login creds"}},
        {"uuid": "2", "type": "user", "created_at": stamp, "message": {"content": body}},
    ]
    out = text(call("read_session", {"sid": SID}))
    assert f"[USER {stamp}] {body}" in out


def test_get_session_info_adds_local_block_for_local_sessions_only(fake, monkeypatch):
    monkeypatch.setattr(
        server,
        "local_info",
        lambda c, sid, links, cursors, created_at="": {"cwd": "/w/infra", "branch": "main"},
    )
    monkeypatch.setattr(fake, "get_session", lambda sid: {"id": sid, "environment_kind": "bridge"})
    assert json.loads(text(call("get_session_info", {"sid": SID})))["local"] == {
        "cwd": "/w/infra",
        "branch": "main",
    }

    monkeypatch.setattr(fake, "get_session", lambda sid: {"id": sid, "environment_kind": "anthropic_cloud"})
    assert "local" not in json.loads(text(call("get_session_info", {"sid": SID})))


def test_session_url_is_omitted(fake, monkeypatch):
    url = "https://claude.ai/code/" + "cshk_" + "01RiC13FpSVnVUEYVNWah9hPsecretsuffix"
    monkeypatch.setattr(fake, "get_session", lambda sid: {"id": sid, "session_url": url})
    out = text(call("get_session_info", {"sid": SID}))
    assert "cshk_" not in out
