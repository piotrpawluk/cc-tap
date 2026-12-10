"""Tests for MCP tool argument handling."""

import asyncio
import json

import pytest

from cc_tap import server, wire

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

    def tail(session_id, want=None, n=50, budget_s=45.0):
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
@pytest.mark.parametrize("tool", ["read_session", "get_session_events"])
def test_session_id_accepted_under_both_names(fake, tool, param):
    call(tool, {param: SID})
    assert fake.seen == [SID]


def test_missing_session_id_names_sid_in_error(fake):
    with pytest.raises(Exception, match="sid"):
        call("read_session", {"format": "text", "last_n": 5})


def test_no_tool_requires_session_id():
    for tool in asyncio.run(server.mcp.list_tools()):
        assert "session_id" not in tool.inputSchema.get("required", [])


def test_list_sessions_raw_returns_unprocessed_objects(fake):
    out = json.loads(text(call("list_sessions_raw", {"full": True})))
    assert out["sessions"] == RAW["data"]
    assert out["api_page"] == {"has_more": False, "count": 2}


def test_list_sessions_raw_omits_bulky_and_sensitive_fields_by_default(fake):
    first = json.loads(text(call("list_sessions_raw", {})))["sessions"][0]
    assert first["session_context"] == {"cwd": "/w/infra", "mcp_config": "<omitted>"}
    assert first["external_metadata"] == {
        "permission_mode_device_proof": "<omitted>",
        "usage": {"cost_usd": 1},
    }


def test_list_sessions_raw_query_matches_title_or_id(fake):
    by_title = json.loads(text(call("list_sessions_raw", {"query": "infra"})))
    by_id = json.loads(text(call("list_sessions_raw", {"query": "4aGn"})))
    assert [s["id"] for s in by_title["sessions"]] == [SID]
    assert [s["id"] for s in by_id["sessions"]] == ["session_01KfYqc1hzxuRoQ3rp4b4aGn"]


def test_list_sessions_raw_applies_filter_and_limit(fake):
    out = json.loads(text(call("list_sessions_raw", {"status_filter": "active", "limit": 1})))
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
    out = text(call("read_session", {"format": "text", "sid": SID}))
    assert "INCOMPLETE" in out
    assert "[ASSISTANT 2026-10-23T13:49:08Z] hi" in out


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
    out = text(call("read_session", {"format": "text", "sid": SID, "last_n": 2}))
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
    out = text(call("read_session", {"format": "text", "sid": SID}))
    assert "[USER 2026-11-04T10:00:00.000000Z] the login page is broken" in out
    assert "[USER 2026-11-05T10:00:00.000000Z] check now" in out
    assert "REDACTED" not in out


def test_read_session_respects_max_chars_and_says_what_was_left_out(fake):
    fake.tail_events = [message(i, text="x" * 500) for i in range(1, 11)]
    out = text(call("read_session", {"format": "text", "sid": SID, "last_n": 10, "max_chars": 1200}))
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
    out = text(call("read_session", {"format": "text", "sid": SID, "last_n": 2, "before": "2026-11-05"}))
    assert "message 3" in out
    assert "message 4" in out
    assert "message 5" not in out
    assert "message 2\n" not in out + "\n"
    assert "Showing 2 conversation events (before 2026-11-05)" in out


def test_read_session_before_an_event_id_reads_directly(history):
    anchor = "00000000-0000-0000-0000-000000000010"
    out = text(call("read_session", {"format": "text", "sid": SID, "last_n": 2, "before": anchor}))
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
    out = text(call("read_session", {"format": "text", "sid": SID}))
    assert f"[USER {stamp}] {body}" in out


def test_session_url_is_omitted(fake):
    url = "https://claude.ai/code/" + "cshk_" + "01RiC13FpSVnVUEYVNWah9hPsecretsuffix"
    RAW["data"][0]["session_url"] = url
    try:
        out = text(call("list_sessions_raw", {}))
    finally:
        del RAW["data"][0]["session_url"]
    assert "cshk_" not in out


SESSIONS = [
    {
        "id": "session_01A",
        "title": "service-account-jira-auth",
        "environment_kind": "bridge",
        "connection_status": "connected",
        "session_status": "idle",
        "status_bucket": "blocked",
        "updated_at": "2999-01-03T00:00:00Z",
        "post_turn_summary": {"needs_action": "Approve deploy to QA", "status_detail": "PC-866 MR open"},
        "external_metadata": {
            "pending_action": {
                "tool_name": "Bash",
                "input": {"command": "glab ci trigger 4711"},
                "request_id": "r1",
            }
        },
    },
    {
        "id": "session_01B",
        "title": "posts",
        "environment_kind": "bridge",
        "connection_status": "disconnected",
        "session_status": "idle",
        "updated_at": "2999-01-02T00:00:00Z",
    },
    {
        "id": "session_01C",
        "title": "cloud thing",
        "environment_kind": "anthropic_cloud",
        "session_status": "idle",
        "updated_at": "2999-01-01T00:00:00Z",
    },
    {
        "id": "session_01D",
        "title": "old local",
        "environment_kind": "bridge",
        "connection_status": "disconnected",
        "session_status": "idle",
        "updated_at": "2020-01-01T00:00:00Z",
    },
]
LOCAL = {
    "session_01A": {"cwd": "/w/infra", "branch": "feature/PC-866"},
    "session_01B": {"cwd": "/w/fb", "branch": "main"},
}


@pytest.fixture
def v2(fake, monkeypatch, tmp_path):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(fake, "list_sessions_raw", lambda: {"data": SESSIONS})
    monkeypatch.setattr(
        fake,
        "get_session",
        lambda sid: next(s for s in SESSIONS if s["id"].endswith(sid.replace("session_", ""))),
    )
    fake.unlinked = 0

    def many(client, sessions, links, cursors):
        return {s["id"]: LOCAL[s["id"]] for s in sessions if s["id"] in LOCAL}, fake.unlinked

    monkeypatch.setattr(server, "link_many", many)
    monkeypatch.setattr(server, "local_info", lambda c, sid, links, cursors, created_at="": LOCAL.get(sid))
    return fake


def listed(args=None):
    return json.loads(text(call("list_sessions", args or {})))


def test_list_sessions_defaults_to_recent_local_sessions(v2):
    out = listed()
    assert [s["sid"] for s in out["sessions"]] == ["session_01A", "session_01B"]
    assert out["total"] == 2
    assert out["next_cursor"] is None
    first = out["sessions"][0]
    assert first["cwd"] == "/w/infra"
    assert first["branch"] == "feature/PC-866"
    assert first["status"] == "waiting_permission"
    assert first["origin"] == "local"
    assert first["meta"]["jira_key"] == "PC-866"
    assert out["sessions"][1]["status"] == "offline"


def test_list_sessions_filters(v2):
    assert [s["sid"] for s in listed({"cwd_prefix": "/w/infra"})["sessions"]] == ["session_01A"]
    assert listed({"cwd_prefix": "/w/inf"})["sessions"] == []
    assert [s["sid"] for s in listed({"status": ["offline"]})["sessions"]] == ["session_01B"]
    assert [s["sid"] for s in listed({"jira_key": "PC-866"})["sessions"]] == ["session_01A"]
    assert [s["sid"] for s in listed({"query": "POSTS"})["sessions"]] == ["session_01B"]
    assert [s["sid"] for s in listed({"origin": "cloud"})["sessions"]] == ["session_01C"]
    assert listed({"origin": "all", "updated_after": "1970-01-01"})["total"] == 4


def test_list_sessions_pages_without_gaps_or_duplicates(v2):
    args = {"origin": "all", "updated_after": "1970-01-01", "limit": 3}
    first = listed(args)
    second = listed({**args, "cursor": first["next_cursor"]})
    sids = [s["sid"] for s in first["sessions"] + second["sessions"]]
    assert sorted(sids) == ["session_01A", "session_01B", "session_01C", "session_01D"]
    assert second["next_cursor"] is None


def test_list_sessions_reports_pending_linking_and_bad_arguments(v2):
    v2.unlinked = 2
    assert listed()["linking_pending"] == 2
    assert listed({"status": ["bogus"]})["error"]["code"] == "invalid_argument"
    assert listed({"updated_after": "yesterday"})["error"]["code"] == "invalid_argument"


def test_set_meta_then_board(v2, tmp_path):
    out = json.loads(text(call("set_meta", {"sid": "01A", "stage": "mr_open", "mr_url": "https://gl/mr/1"})))
    assert out["meta"]["stage"] == "mr_open"
    assert out["meta"]["jira_key"] == "PC-866"
    assert json.loads((tmp_path / "audit.jsonl").read_text())["tool"] == "set_meta"

    raw_board = text(call("board", {}))
    rows = json.loads(raw_board)["rows"]
    assert rows[0] == {
        "jira_key": "PC-866",
        "stage": "mr_open",
        "status": "waiting_permission",
        "title": "service-account-jira-auth",
        "sid": "session_01A",
        "pending": "Bash: glab ci trigger 4711",
        "mr_url": "https://gl/mr/1",
    }
    assert rows[1]["title"] == "posts"
    assert len(raw_board) < 2000

    assert (
        json.loads(text(call("set_meta", {"sid": "01A", "stage": "nope"})))["error"]["code"]
        == "invalid_argument"
    )
    cleared = json.loads(text(call("set_meta", {"sid": "01A", "mr_url": "-"})))
    assert cleared["meta"]["mr_url"] is None


def test_get_session_returns_the_session_object_with_details(v2):
    out = json.loads(text(call("get_session", {"sid": "01A"})))
    assert out["sid"] == "session_01A"
    assert out["cwd"] == "/w/infra"
    assert out["api"]["status_bucket"] == "blocked"
    assert "model" in out
    assert "usage" in out


def test_get_session_maps_missing_session_to_not_found(v2, monkeypatch):
    import requests

    def missing(sid):
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(v2, "get_session", missing)
    assert json.loads(text(call("get_session", {"sid": "01Z"})))["error"]["code"] == "not_found"


def test_malformed_sid_is_an_invalid_argument_not_a_bridge_error(v2, monkeypatch):
    import requests

    def rejected(sid):
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(v2, "get_session", rejected)
    error = json.loads(text(call("get_session", {"sid": "session_01NieIstniejeAAAAAAAAAAAAAA"})))["error"]
    assert error["code"] == "invalid_argument"
    assert "Retrying will not help" in error["hint"]


def test_shared_transcript_does_not_set_last_activity(v2, monkeypatch):
    shared = {"cwd": "/w/infra", "transcript": "/t/x.jsonl", "transcript_modified_at": "2999-06-01T00:00:00Z"}

    def many(client, sessions, links, cursors):
        return {s["id"]: dict(shared) for s in sessions}, 0

    monkeypatch.setattr(server, "link_many", many)
    by_sid = {s["sid"]: s for s in listed()["sessions"]}
    assert by_sid["session_01A"]["last_activity_at"] == "2999-01-03T00:00:00Z"
    assert by_sid["session_01B"]["last_activity_at"] == "2999-01-02T00:00:00Z"


@pytest.fixture
def actions(v2, monkeypatch):
    v2.sent = []
    monkeypatch.setattr(
        v2, "send_message", lambda sid, msg, mid=None: v2.sent.append((sid, msg)), raising=False
    )
    monkeypatch.setattr(v2, "send_presence", lambda sid: 20, raising=False)
    monkeypatch.setattr(server, "_picked_up", lambda client, sid, cursor, timeout_s: True)
    return v2


def tool(name, args):
    return json.loads(text(call(name, args)))


def test_send_message_tags_the_text_and_audits_without_content(actions, tmp_path):
    out = tool("send_message", {"sid": "01A", "text": "apply the review notes"})
    assert out["status"] == "sent"
    assert out["message_id"]
    assert actions.sent == [("session_01A", "[orchestrator] apply the review notes")]
    entry = json.loads((tmp_path / "audit.jsonl").read_text())
    assert entry["tool"] == "send_message"
    assert entry["sid"] == "session_01A"
    assert "review" not in entry["summary"]
    assert entry["summary"].startswith("sha256:")


def working(monkeypatch):
    """Make the first fixture session look like it is in the middle of a turn."""
    monkeypatch.setitem(SESSIONS[0], "status_bucket", "working")
    monkeypatch.setitem(SESSIONS[0], "external_metadata", {})


def test_send_message_refuses_offline_and_busy_sessions(actions, monkeypatch):
    assert tool("send_message", {"sid": "01B", "text": "hi"})["error"]["code"] == "offline"
    working(monkeypatch)
    actions.tail_events = [{"uuid": "1", "type": "assistant", "message": {"content": "working"}}]
    assert tool("send_message", {"sid": "01A", "text": "hi"})["error"]["code"] == "busy"
    assert actions.sent == []
    assert tool("send_message", {"sid": "01A", "text": "hi", "queue": True})["status"] == "sent"


def test_send_message_is_not_busy_once_the_turn_has_ended(actions, monkeypatch):
    working(monkeypatch)
    actions.tail_events = [{"uuid": "1", "type": "assistant"}, {"uuid": "2", "type": "result"}]
    assert tool("send_message", {"sid": "01A", "text": "hi"})["status"] == "sent"


def test_send_message_wait_returns_the_reply(actions, monkeypatch):
    actions.tail_events = [{"uuid": "c0", "type": "result"}]
    monkeypatch.setattr(
        server.control,
        "wait_for_reply",
        lambda client, sid, cursor, timeout_s, **kw: {
            "status": "idle",
            "response": f"after {cursor} in {timeout_s}s",
        },
    )
    out = tool("send_message", {"sid": "01A", "text": "go", "wait": True, "timeout_s": 30})
    assert out["status"] == "idle"
    assert out["response"] == "after c0 in 30s"
    assert out["message_id"]


def test_send_message_wait_does_not_send_before_history_is_caught_up(actions):
    actions.tail_info = {"complete": False, "stopped": "budget", "forward_events": 3, "newest_event_at": "t3"}
    assert tool("send_message", {"sid": "01A", "text": "go", "wait": True})["error"]["code"] == "timeout"
    assert actions.sent == []


def test_interrupt_session_on_a_session_that_is_not_running(actions):
    assert tool("interrupt_session", {"sid": "01A"}) == {
        "status": "waiting_permission",
        "was_running": False,
        "stopped": False,
        "interrupt_confirmed": False,
    }


def test_interrupt_session_does_not_claim_an_interrupt_it_cannot_show(actions, monkeypatch):
    working(monkeypatch)
    actions.tail_events = [{"uuid": "c0", "type": "user"}]

    def interrupt(sid):
        monkeypatch.setitem(SESSIONS[0], "status_bucket", "completed")

    monkeypatch.setattr(actions, "send_interrupt", interrupt, raising=False)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(actions, "get_events_page", lambda sid, params=None: {"data": [{"type": "result"}]})
    out = tool("interrupt_session", {"sid": "01A"})
    assert out["was_running"] is True
    assert out["stopped"] is True
    assert out["interrupt_confirmed"] is False
    assert "may have ended by itself" in out["note"]


def test_refused_calls_are_audited(actions, tmp_path):
    tool("send_message", {"sid": "01B", "text": "hi"})
    tool("start_session", {"cwd": "/tmp", "prompt": "x"})
    entries = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [(e["tool"], e["result"]) for e in entries] == [
        ("send_message", "refused: offline"),
        ("start_session", "refused: cwd_not_allowed"),
    ]
    assert entries[0]["sid"] == "01B"
    assert entries[0]["summary"].startswith("sha256:")
    assert entries[1]["summary"].startswith("/tmp prompt sha256:")


def test_start_session_offers_auto_mode_only_when_enabled(actions, starting, tmp_path):
    args = {"cwd": str(starting), "prompt": "x", "permission_mode": "auto"}
    assert tool("start_session", args)["error"]["code"] == "invalid_argument"
    config = json.loads((tmp_path / "config.json").read_text())
    (tmp_path / "config.json").write_text(json.dumps({**config, "allow_auto_mode": True}))
    assert tool("start_session", args)["sid"] == "session_01NEW"


def test_interrupt_marker_is_not_shown_as_a_user_message(fake):
    fake.tail_events = [message(4, "user", "[Request interrupted by user]")]
    out = text(call("read_session", {"format": "text", "sid": SID}))
    assert "[INTERRUPTED 2026-11-04T10:00:00.000000Z]" in out
    assert "[USER" not in out


@pytest.fixture
def starting(actions, monkeypatch, tmp_path):
    allowed = tmp_path / "infra"
    allowed.mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"allowed_dirs": [str(allowed)], "max_running": 1}))
    actions.launched = []

    class Done:
        returncode = 0
        stdout = stderr = ""

    def launch(command, cwd):
        actions.launched.append((command, cwd))
        SESSIONS.append(
            {
                "id": "session_01NEW",
                "title": command[command.index("--name") + 1],
                "environment_kind": "bridge",
                "connection_status": "connected",
                "session_status": "running",
                "created_at": "2999-01-01T00:00:00Z",
                "updated_at": "2999-01-01T00:00:00Z",
            }
        )
        return Done()

    monkeypatch.setattr(server.control, "launch", launch)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    yield allowed
    SESSIONS[:] = [s for s in SESSIONS if s["id"] != "session_01NEW"]


def test_start_session_starts_in_an_allowed_directory(actions, starting, tmp_path):
    out = tool(
        "start_session", {"cwd": str(starting), "prompt": "analyse", "jira_key": "PC-900", "branch": "PC-900"}
    )
    assert out["sid"] == "session_01NEW"
    assert out["title"] == "PC-900"
    assert out["cwd"] == str(starting.resolve())
    assert out["meta"]["jira_key"] == "PC-900"
    assert out["meta"]["started_by"] == "orchestrator"
    assert "local_session_id" not in out
    assert out["permission_mode"] == "default"
    assert out["repo"] is None

    command, cwd = actions.launched[0]
    assert cwd == str(starting.resolve())
    scratch = out["meta"]["scratch"]
    assert scratch.startswith(str(tmp_path / "scratch" / "PC-900-"))
    assert (tmp_path / "scratch").is_dir()
    assert (
        command[-1].startswith("[orchestrator] Working directory: ") and "\nScratch directory:" in command[-1]
    )
    assert scratch in command[-1]
    assert "Work on git branch 'PC-900'" in command[-1]
    assert json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])["result"] == "started"


def test_start_session_links_the_transcript_so_guard_lines_carry_the_sid(actions, starting, monkeypatch):
    tries = []

    def linking(c, sid, links, cursors, created_at=""):
        tries.append(sid)
        return {"transcript": "/p/x/local-1.jsonl"} if len(tries) == 2 else {"transcript": None}

    monkeypatch.setattr(server, "local_info", linking)
    out = tool("start_session", {"cwd": str(starting), "prompt": "x"})
    assert out["sid"] == "session_01NEW"
    assert tries == ["session_01NEW", "session_01NEW"]


def test_start_session_describes_the_git_checkout_it_starts_in(actions, starting):
    (starting / ".git").mkdir()
    (starting / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    out = tool("start_session", {"cwd": str(starting), "prompt": "x", "permission_mode": "plan"})
    assert out["repo"] == str(starting.resolve())
    assert out["branch"] == "main"
    assert out["worktree"] is None
    assert out["repos"] == [
        {"path": str(starting.resolve()), "branch": "main", "worktree": False, "edited": False}
    ]
    assert out["permission_mode"] == "plan"


def test_start_session_refuses_other_directories_and_modes(actions, starting, tmp_path):
    assert tool("start_session", {"cwd": str(tmp_path), "prompt": "x"})["error"]["code"] == "cwd_not_allowed"
    bad_mode = {"cwd": str(starting), "prompt": "x", "permission_mode": "bypassPermissions"}
    assert tool("start_session", bad_mode)["error"]["code"] == "invalid_argument"
    assert actions.launched == []


def test_start_session_respects_the_running_limit(actions, starting):
    assert (
        tool("start_session", {"cwd": str(starting), "prompt": "one", "title": "first"})["sid"]
        == "session_01NEW"
    )
    second = tool("start_session", {"cwd": str(starting), "prompt": "two", "title": "second"})
    assert second["error"]["code"] == "limit_reached"
    assert len(actions.launched) == 1


def test_get_session_events_drops_bulky_client_answers_but_keeps_permission_answers(fake):
    usage = {
        "type": "control_response",
        "response": {"request_id": "u", "response": {"agents": ["a" * 50] * 100}},
    }
    deny = {"type": "control_response", "response": {"request_id": "r", "response": {"behavior": "deny"}}}
    init = {"type": "system", "subtype": "init", "skills": ["s" * 40] * 100, "cwd": ""}
    fake.tail_events = [usage, deny, init]
    events = json.loads(text(call("get_session_events", {"sid": SID})))["events"]
    assert events[0]["response"]["response"].startswith("<omitted ")
    assert events[1]["response"]["response"] == {"behavior": "deny"}
    assert events[2]["skills"] == "<omitted list of 100 items>"
    full = json.loads(text(call("get_session_events", {"sid": SID, "full": True})))["events"]
    assert len(full[0]["response"]["response"]["agents"]) == 100


def test_get_session_events_respects_max_chars(fake):
    fake.tail_events = [
        {"uuid": str(i), "type": "user", "message": {"content": "x" * 400}} for i in range(10)
    ]
    out = json.loads(text(call("get_session_events", {"sid": SID, "max_chars": 1500})))
    assert [e["uuid"] for e in out["events"]] == ["7", "8", "9"]
    assert out["omitted_for_size"] == 7


def test_wait_session_follows_the_current_turn_without_sending(actions, monkeypatch):
    actions.tail_events = [
        {"uuid": "u1", "type": "user", "message": {"content": "go"}},
        {"uuid": "a1", "type": "assistant", "message": {"content": "working"}},
    ]
    polled = []

    def page(sid, params=None):
        polled.append(params)
        return {
            "data": [
                {"uuid": "a2", "type": "assistant", "message": {"content": "done"}},
                {"uuid": "r", "type": "result"},
            ]
        }

    monkeypatch.setattr(actions, "get_events_page", page)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    out = tool("wait_session", {"sid": "01A", "timeout_s": 5})
    assert out["status"] == "idle"
    assert out["response"] == "working\n\ndone"
    assert polled == [{"after_id": "a1"}]
    assert actions.sent == []


def test_waits_are_capped_below_the_bridge_limit(actions, monkeypatch):
    actions.tail_events = [{"uuid": "c0", "type": "result"}]
    asked = {}

    def fake_wait(client, sid, cursor, timeout_s, **kw):
        asked["timeout_s"] = timeout_s
        return {"status": "running", "timed_out": True, "response_so_far": "", "tools_used": []}

    monkeypatch.setattr(server.control, "wait_for_reply", fake_wait)
    out = tool("send_message", {"sid": "01A", "text": "go", "wait": True, "timeout_s": 240})
    assert asked["timeout_s"] == 110
    assert out["timeout_capped_to"] == 110
    assert out["status"] == "running"


def test_message_nobody_picks_up_is_an_offline_error_not_sent(actions, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_picked_up", lambda client, sid, cursor, timeout_s: False)
    monkeypatch.setitem(SESSIONS[0], "updated_at", "2026-12-02T17:11:00Z")
    out = tool("send_message", {"sid": "01A", "text": "go"})
    assert out["error"]["code"] == "offline"
    assert out["delivered"] is True
    assert out["picked_up"] is False
    assert out["message_id"]
    assert len(actions.sent) == 1
    # From now on the session is shown as offline, whatever the session list says.
    listed_now = {s["sid"]: s for s in listed({"updated_after": "1970-01-01"})["sessions"]}
    assert listed_now["session_01A"]["status"] == "offline"
    assert listed_now["session_01A"]["worker_alive"] is False
    assert "not_picked_up" in (tmp_path / "audit.jsonl").read_text()


def test_wait_without_any_sign_of_life_is_an_offline_error(actions, monkeypatch):
    actions.tail_events = [{"uuid": "c0", "type": "result"}]
    quiet = {
        "status": "running",
        "timed_out": True,
        "response_so_far": "",
        "tools_used": [],
        "no_worker_activity": True,
    }
    monkeypatch.setattr(server.control, "wait_for_reply", lambda client, sid, cursor, timeout_s, **kw: quiet)
    out = tool("send_message", {"sid": "01A", "text": "go", "wait": True})
    assert out["error"]["code"] == "offline"
    assert out["picked_up"] is False


def test_retry_with_the_same_message_id_is_not_delivered_twice(actions, monkeypatch):
    mid = "11111111-2222-3333-4444-555555555555"
    actions.tail_events = [
        {"uuid": mid, "type": "user", "message": {"content": "[orchestrator] go"}},
        {"uuid": "a1", "type": "assistant", "message": {"content": "done"}},
        {"uuid": "r1", "type": "result"},
    ]
    out = tool("send_message", {"sid": "01A", "text": "go", "wait": True, "message_id": mid})
    assert out["duplicate"] is True
    assert out["status"] == "idle"
    assert out["response"] == "done"
    assert actions.sent == []
    assert (
        tool("send_message", {"sid": "01A", "text": "go", "message_id": "nope"})["error"]["code"]
        == "invalid_argument"
    )


def test_wait_any_returns_the_first_finished_session(actions, monkeypatch):
    actions.tail_events = [{"uuid": "u1", "type": "user", "message": {"content": "go"}}]

    def page(sid, params=None):
        if sid == "session_01C":
            return {
                "data": [
                    {"uuid": "a", "type": "assistant", "message": {"content": "ready"}},
                    {"uuid": "r", "type": "result"},
                ]
            }
        return {"data": []}

    monkeypatch.setattr(actions, "get_events_page", page)
    monkeypatch.setattr(server.control.time, "sleep", lambda s: None)
    out = tool("wait_any", {"sids": ["01A", "01C"], "timeout_s": 5})
    assert out["sid"] == "session_01C"
    assert out["response"] == "ready"
    assert out["others"] == {"session_01A": {"status": "running"}}
    assert tool("wait_any", {"sids": []})["error"]["code"] == "invalid_argument"


def test_listing_remembers_what_events_show(v2):
    v2.tail_events = [
        {"type": "system", "subtype": "status", "permissionMode": "bypassPermissions"},
        {
            "uuid": "a1",
            "type": "assistant",
            "created_at": "2999-01-03T00:00:00Z",
            "message": {"content": "Opened https://gitlab.com/g/p/-/merge_requests/199"},
        },
    ]
    first = {s["sid"]: s for s in listed()["sessions"]}["session_01A"]
    assert first["permission_mode"] == "bypassPermissions"
    assert first["last_assistant_at"] == "2999-01-03T00:00:00Z"
    assert first["meta"]["mr_urls"] == ["https://gitlab.com/g/p/-/merge_requests/199"]
    assert first["meta"]["mr_url"] == "https://gitlab.com/g/p/-/merge_requests/199"
    row = next(r for r in json.loads(text(call("board", {})))["rows"] if r["sid"] == "session_01A")
    assert row["bypass"] is True
    # Unchanged sessions are not read again.
    v2.seen.clear()
    listed()
    assert v2.seen == []


def test_derived_jira_key_survives_when_its_source_text_changes(v2, monkeypatch):
    assert {s["sid"]: s for s in listed()["sessions"]}["session_01A"]["meta"]["jira_key"] == "PC-866"
    monkeypatch.setitem(SESSIONS[0], "post_turn_summary", {"status_detail": "brainstorm!200 green"})
    monkeypatch.setitem(SESSIONS[0], "updated_at", "2999-01-04T00:00:00Z")
    again = {s["sid"]: s for s in listed()["sessions"]}["session_01A"]
    assert again["meta"]["jira_key"] == "PC-866"
    cleared = json.loads(text(call("set_meta", {"sid": "01A", "jira_key": "-"})))
    assert cleared["meta"]["jira_key"] is None


def test_turn_outcome_is_audited_when_something_was_stopped(actions, monkeypatch, tmp_path):
    actions.tail_events = [{"uuid": "c0", "type": "result"}]
    outcome = {
        "status": "idle",
        "response": "no",
        "tools_used": ["Bash"],
        "permission_denied": [{"text": "x"}],
    }
    monkeypatch.setattr(
        server.control, "wait_for_reply", lambda client, sid, cursor, timeout_s, **kw: outcome
    )
    tool("send_message", {"sid": "01A", "text": "go", "wait": True})
    last = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert last["summary"] == "turn: blocked_by_policy=0 denied_by_user=1"
    assert last["result"] == "idle"


def read(args):
    return json.loads(text(call("read_session", args)))


def tool_call(i, command):
    block = {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": command}}
    return {**message(i), "message": {"content": [block]}}


def tool_output(i, output):
    block = {"type": "tool_result", "tool_use_id": f"t{i}", "content": output}
    return {**message(i, "user"), "message": {"content": [block]}}


def test_read_session_returns_json_events(fake):
    fake.tail_events = [message(1, "user", "do it"), tool_call(2, "pytest -q"), message(3, text="done")]
    out = read({"sid": SID})
    assert out["events"] == [
        {
            "event_id": message(1)["uuid"],
            "role": "user",
            "text": "do it",
            "ts": "2026-11-01T10:00:00.000000Z",
        },
        {
            "event_id": message(3)["uuid"],
            "role": "assistant",
            "text": "done",
            "ts": "2026-11-03T10:00:00.000000Z",
        },
    ]
    assert out["truncated"] is False
    assert "older_before" not in out
    assert out["next_since_event_id"] == message(3)["uuid"]


def test_read_session_roles_and_tool_lines(fake):
    fake.tail_events = [
        message(1, "user", "do it"),
        tool_call(2, "pytest -q"),
        tool_output(3, "5 passed\nin 0.1s"),
        message(4, "user", "[Request interrupted by user]"),
    ]
    tools = read({"sid": SID, "roles": ["tool"]})["events"]
    assert [e["text"] for e in tools] == ["Bash: pytest -q"]
    with_output = read({"sid": SID, "roles": ["tool"], "include_tool_output": True})["events"]
    assert [e["text"] for e in with_output] == ["Bash: pytest -q", "result: 5 passed"]
    assert [e["role"] for e in read({"sid": SID})["events"]] == ["user", "interrupted"]
    assert read({"sid": SID, "roles": ["bogus"]})["error"]["code"] == "invalid_argument"


def test_read_session_masks_secrets_in_json(fake):
    fake.tail_events = [message(1, "user", "password: Hunter2! ok")]
    event = read({"sid": SID})["events"][0]
    assert event["text"] == "password: ***REDACTED*** ok"
    assert event["ts"] == "2026-11-01T10:00:00.000000Z"


def test_read_session_json_respects_max_chars_keeping_the_newest(fake):
    fake.tail_events = [message(i, text="x" * 500) for i in range(1, 11)]
    out = read({"sid": SID, "last_n": 10, "max_chars": 1300})
    assert [e["ts"][:10] for e in out["events"]] == ["2026-11-09", "2026-11-10"]
    assert out["truncated"] is True
    assert sum(len(e["text"]) for e in out["events"]) <= 1300
    one = read({"sid": SID, "last_n": 10, "max_chars": 300})["events"]
    assert len(one) == 1
    assert one[0]["cut"] is True
    assert len(one[0]["text"]) <= 300


def test_read_session_since_event_id_pages_forward(history):
    first = read({"sid": SID, "since_event_id": message(15)["uuid"], "last_n": 2})
    assert [e["text"] for e in first["events"]] == ["message 16", "message 17"]
    assert first["truncated"] is True
    second = read({"sid": SID, "since_event_id": first["next_since_event_id"], "last_n": 10})
    assert [e["text"] for e in second["events"]] == ["message 18", "message 19", "message 20"]
    assert second["truncated"] is False
    assert second["next_since_event_id"] == message(20)["uuid"]
    nothing = read({"sid": SID, "since_event_id": second["next_since_event_id"]})
    assert nothing == {"events": [], "truncated": False, "next_since_event_id": message(20)["uuid"]}


def test_read_session_since_event_id_validation(fake):
    assert read({"sid": SID, "since_event_id": "nope"})["error"]["code"] == "invalid_argument"
    both = {"sid": SID, "since_event_id": message(1)["uuid"], "before": "2026-11-05"}
    assert read(both)["error"]["code"] == "invalid_argument"


def test_tool_events_carry_their_outcome(fake):
    blocked = tool_output(3, "PreToolUse:Bash hook error: Blocked by cc-tap: production")
    blocked["message"]["content"][0]["tool_use_id"] = "t2"
    fine = tool_output(5, "test")
    fine["message"]["content"][0]["tool_use_id"] = "t4"
    fake.tail_events = [
        tool_call(2, "echo prod_aoa_deploy"),
        blocked,
        tool_call(4, "echo test"),
        fine,
        tool_call(6, "ls"),
    ]
    events = read({"sid": SID, "roles": ["tool"]})["events"]
    assert [(e["text"], e.get("outcome")) for e in events] == [
        ("Bash: echo prod_aoa_deploy", "blocked"),
        ("Bash: echo test", "ok"),
        ("Bash: ls", None),
    ]


def test_filtered_view_returns_the_session_cursor_and_no_false_older_page(history):
    history.events.append(message(21, "user", "latest"))
    out = read({"sid": SID, "roles": ["user"], "last_n": 5})
    assert [e["text"] for e in out["events"]] == ["latest"]
    assert out["next_since_event_id"] == message(21)["uuid"]
    assert "older_before" not in out
    full = read({"sid": SID, "last_n": 3})
    assert full["older_before"] == full["events"][0]["event_id"]
    assert full["next_since_event_id"] == message(21)["uuid"]


def test_since_reports_the_newest_event_time(history):
    out = read({"sid": SID, "since_event_id": message(18)["uuid"]})
    assert out["newest_event_at"] == message(20)["created_at"]


def test_long_answer_without_events_counts_as_picked_up(v2, monkeypatch):
    v2.sent = []
    monkeypatch.setattr(v2, "send_message", lambda sid, msg, mid=None: v2.sent.append(sid), raising=False)
    monkeypatch.setattr(v2, "send_presence", lambda sid: 20, raising=False)
    monkeypatch.setattr(v2, "get_events_page", lambda sid, params=None: {"data": []})
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server, "_is_working", lambda sid: True)
    out = json.loads(text(call("send_message", {"sid": "01A", "text": "write a long essay"})))
    assert out["status"] == "sent"
    assert out["picked_up"] is True


def test_observing_a_session_reads_back_to_its_last_messages(v2, monkeypatch):
    asked = {}

    def tail(session_id, want=None, n=50, budget_s=45.0):
        asked.update(n=n, wants_text=want({"type": "assistant", "message": {"content": "hi"}}))
        asked["skips_housekeeping"] = not want({"type": "system", "subtype": "init"})
        return v2.tail_events, v2.tail_info

    monkeypatch.setattr(server, "_tail", tail)
    json.loads(text(call("get_session", {"sid": "01A"})))
    assert asked == {"n": 2, "wants_text": True, "skips_housekeeping": True}


def model_iso(offset_s):
    """An ISO time relative to now, for fixtures that must fall inside the default window."""
    return server.model._iso(server.time.time() + offset_s)


@pytest.fixture
def closing(actions, monkeypatch):
    actions.archived = []
    actions.stopped = []
    monkeypatch.setattr(actions, "archive_session", lambda sid: actions.archived.append(sid), raising=False)
    # Last active before the close, as a real session would be.
    monkeypatch.setitem(SESSIONS[1], "updated_at", model_iso(-3600))
    monkeypatch.setattr(
        server.control, "stop_process", lambda cfg, local: actions.stopped.append(local) or "stopped"
    )
    return actions


def test_close_offline_session_drops_its_queued_message(closing, tmp_path):
    closing.tail_events = [
        {"uuid": "r0", "type": "result"},
        {
            "uuid": "m1",
            "type": "user",
            "message": {"content": "[orchestrator] tag and deploy feed-ui to QA " + "x" * 200},
        },
    ]
    out = tool("close_session", {"sid": "01B", "reason": "night run finished"})
    assert out["status"] == "archived"
    assert out["process"] == "not_running"
    assert out["archived_in_api"] is True
    assert [m["message_id"] for m in out["dropped_messages"]] == ["m1"]
    assert len(out["dropped_messages"][0]["text"]) == 100
    assert closing.archived == ["session_01B"]
    assert closing.stopped == []

    entry = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert (entry["tool"], entry["sid"], entry["result"]) == ("close_session", "session_01B", "closed")
    assert entry["summary"].startswith("night run finished | dropped=1")

    stored = json.loads((tmp_path / "meta.json").read_text())["01B"]["closed"]
    assert stored["dropped"][0]["text"].startswith("[orchestrator] tag and deploy feed-ui to QA")

    rows = json.loads(text(call("board", {})))["rows"]
    assert "session_01B" not in [r["sid"] for r in rows]
    shown = json.loads(text(call("board", {"include_archived": True})))["rows"]
    assert next(r for r in shown if r["sid"] == "session_01B")["status"] == "archived"

    assert tool("send_message", {"sid": "01B", "text": "hi"})["error"]["code"] == "archived"
    assert tool("close_session", {"sid": "01B"})["already_closed"] is True


def test_close_running_session_is_refused_and_changes_nothing(closing, monkeypatch, tmp_path):
    working(monkeypatch)
    out = tool("close_session", {"sid": "01A", "reason": "x"})
    assert out["error"]["code"] == "busy"
    assert closing.archived == []
    assert closing.stopped == []
    meta_file = tmp_path / "meta.json"
    stored = json.loads(meta_file.read_text()) if meta_file.exists() else {}
    assert "closed" not in stored.get("01A", {})


def test_close_waiting_session_is_refused(closing):
    assert tool("close_session", {"sid": "01A"})["error"]["code"] == "busy"


def test_close_live_session_stops_its_process_first(closing, monkeypatch, tmp_path):
    monkeypatch.setitem(SESSIONS[0], "status_bucket", "completed")
    monkeypatch.setitem(SESSIONS[0], "external_metadata", {})
    (tmp_path / "links.json").write_text(json.dumps({"01A": "/p/-w-infra/local-9.jsonl"}))
    seen = []
    monkeypatch.setattr(
        server.control, "find_background_id", lambda cfg, local, title: seen.append(local) or "e1e77810"
    )
    out = tool("close_session", {"sid": "01A", "reason": "done"})
    assert out["process"] == "stopped"
    # claude stop gets the short background ID, looked up through the transcript's ID.
    assert seen == ["local-9"]
    assert closing.stopped == ["e1e77810"]
    assert closing.archived == ["session_01A"]


def test_close_still_marks_the_session_closed_when_the_api_refuses(closing, monkeypatch):
    import requests

    def refused(sid):
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(closing, "archive_session", refused)
    out = tool("close_session", {"sid": "01B", "reason": "x"})
    assert out["status"] == "archived"
    assert out["archived_in_api"] is False
    assert "HTTP 404" in out["note"]
    assert listed({"status": ["archived"]})["sessions"][0]["sid"] == "session_01B"


def test_close_sessions_reports_each_session(closing):
    out = tool("close_sessions", {"sids": ["01B", "01A"], "reason": "cleanup"})
    assert out["results"]["01B"]["status"] == "archived"
    assert out["results"]["01A"]["error"]["code"] == "busy"
    assert tool("close_sessions", {"sids": []})["error"]["code"] == "invalid_argument"


@pytest.fixture
def compact(v2, monkeypatch):
    monkeypatch.setattr(server, "COMPACT", True)
    return v2


def test_compact_list_is_a_table_with_handles(compact):
    out = tool("list_sessions", {})
    table = out["sessions"]
    assert table["cols"][:2] == ["id", "status"]
    ids = [row[0] for row in table["rows"]]
    assert all(wire.is_handle(i) for i in ids) and len(set(ids)) == len(ids)
    assert "next_cursor" not in out  # nothing more to page through


def test_compact_list_takes_fields_and_rejects_unknown_ones(compact):
    out = tool("list_sessions", {"fields": ["id", "title"]})
    assert out["sessions"]["cols"] == ["id", "title"]
    assert tool("list_sessions", {"fields": ["nope"]})["error"]["code"] == "invalid_argument"


def test_handle_from_a_list_is_accepted_by_other_tools(compact):
    table = tool("list_sessions", {"fields": ["id", "title"]})["sessions"]
    handle = table["rows"][0][0]
    got = tool("get_session", {"sid": handle})
    assert got["id"] == handle
    assert got["sid"].startswith("session_")  # get_session is where the long ID can be looked up


def test_unknown_handle_is_not_found(compact):
    assert tool("get_session", {"sid": "s999"})["error"]["code"] == "not_found"


def test_jira_key_resolves_to_its_one_open_session(compact, tmp_path):
    (tmp_path / "meta.json").write_text(json.dumps({"01A": {"jira_key": "PC-7"}}))
    assert tool("get_session", {"sid": "PC-7"})["sid"] == "session_01A"


def test_jira_key_with_two_open_sessions_is_ambiguous(compact, tmp_path):
    (tmp_path / "meta.json").write_text(
        json.dumps({"01A": {"jira_key": "PC-7"}, "01B": {"jira_key": "PC-7"}})
    )
    error = tool("get_session", {"sid": "PC-7"})["error"]
    assert error["code"] == "ambiguous"
    assert "s1" in error["message"] and "s2" in error["message"]


def test_jira_key_ignores_closed_sessions(compact, tmp_path):
    stored = {"01A": {"jira_key": "PC-7"}, "01B": {"jira_key": "PC-7", "closed": {"at": "x"}}}
    (tmp_path / "meta.json").write_text(json.dumps(stored))
    assert tool("get_session", {"sid": "PC-7"})["sid"] == "session_01A"
    assert tool("get_session", {"sid": "PC-8"})["error"]["code"] == "not_found"


def test_compact_board_is_a_table(compact):
    rows = tool("board", {})["board"]
    assert "id" in rows["cols"] and "status" in rows["cols"]
    assert all(wire.is_handle(r[rows["cols"].index("id")]) for r in rows["rows"])


def test_close_session_takes_a_list(closing):
    out = tool("close_session", {"sid": ["01B"], "reason": "cleanup"})
    assert out["results"]["01B"]["status"] == "archived"


def test_wait_any_takes_a_single_id(actions, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "_wait_any", lambda sids, t, p, d: seen.append(sids) or "{}")
    tool("wait_any", {"sids": "01A"})
    assert seen == [["01A"]]


def test_offered_tools_leave_out_diagnostics_and_merged_ones():
    hidden = server.hidden_tools({"debug_tools": False})
    assert {
        "probe_events",
        "list_sessions_raw",
        "get_session_events",
        "wait_session",
        "close_sessions",
    } == set(hidden)
    assert set(server.hidden_tools({"debug_tools": True})) == {"wait_session", "close_sessions"}


def test_tool_descriptions_stay_short():
    import asyncio

    hidden = set(server.hidden_tools({"debug_tools": False}))
    tools = [t for t in asyncio.run(server.mcp.list_tools()) if t.name not in hidden]
    size = sum(len(t.description or "") + len(json.dumps(t.inputSchema)) for t in tools)
    assert size < 10500, size  # 14 tools; tick, handoff_session and note_env came with v3


def test_guide_names_the_id_forms():
    out = text(call("guide", {}))
    assert "handle" in out and "Jira key" in out


def test_start_session_passes_model_effort_and_the_worker_setup(actions, starting, tmp_path):
    out = tool("start_session", {"cwd": str(starting), "prompt": "check", "model": "haiku", "effort": "low"})
    command, _ = actions.launched[0]
    assert command[command.index("--model") + 1] == "haiku"
    assert command[command.index("--effort") + 1] == "low"
    worker_dir = tmp_path / "worker"
    assert command[command.index("--settings") + 1] == str(worker_dir / "settings.json")
    assert command[command.index("--plugin-dir") + 1] == str(worker_dir / "plugin")
    assert "--strict-mcp-config" in command
    assert json.loads((worker_dir / "settings.json").read_text())["outputStyle"] == "cc-tap-worker:worker"
    assert out["meta"]["model"] == "haiku" and out["meta"]["effort"] == "low"


def test_start_session_defaults_to_opus_medium_and_rejects_unknown_values(actions, starting):
    tool("start_session", {"cwd": str(starting), "prompt": "check"})
    command, _ = actions.launched[0]
    assert command[command.index("--model") + 1] == "opus"
    assert command[command.index("--effort") + 1] == "medium"
    error = tool("start_session", {"cwd": str(starting), "prompt": "check", "model": "gpt"})["error"]
    assert error["code"] == "invalid_argument"
    assert len(actions.launched) == 1


def test_turn_result_carries_the_report_and_drops_the_prose_when_compact(compact, tmp_path):
    reply = "Did the work.\nR: need_peter | mr=https://g/x/-/merge_requests/3 | next=merge | Tests pass."
    full = server._present_turn("session_01A", {"status": "idle", "response": reply}, "full")
    assert full["report"] == {
        "state": "need_peter",
        "mr": "https://g/x/-/merge_requests/3",
        "next": "merge",
        "text": "Tests pass.",
    }
    assert full["response"] == reply
    short = server._present_turn("session_01A", {"status": "idle", "response": reply})
    assert "response" not in short and short["report"]["state"] == "need_peter"
    # The MR named in the report is remembered for the board.
    assert (
        json.loads((tmp_path / "meta.json").read_text())["01A"]["mr_url"] == "https://g/x/-/merge_requests/3"
    )


def test_reply_without_a_report_is_cut_when_compact(compact):
    out = server._present_turn("session_01A", {"status": "idle", "response": "x" * 2000})
    assert len(out["response"]) == 600 and out["response_cut"] is True and "report" not in out


def test_full_results_keep_the_reply_as_it_is(v2):
    out = server._present_turn("session_01A", {"status": "idle", "response": "x" * 2000})
    assert len(out["response"]) == 2000


def test_handoff_closes_the_old_session_and_starts_one_with_the_note(fake, monkeypatch):
    calls = []
    monkeypatch.setattr(
        server, "local_info", lambda c, sid, links, cursors, **kw: {"cwd": "/w/infra", "worktree": None}
    )

    def send(sid, text_, wait, timeout_s, queue, message_id, detail=""):
        calls.append(("send", text_))
        return json.dumps({"status": "idle", "report": {"state": "done", "file": "~/s/handoff.md"}})

    def close(sid, reason):
        calls.append(("close", sid))
        return {"sid": sid, "status": "archived", "dropped_messages": []}

    def start(cwd, prompt, title, jira_key, branch, mode, model_name="", effort="", account=""):
        calls.append(("start", cwd, prompt, model_name, effort))
        return json.dumps({"sid": "session_new", "status": "running"})

    monkeypatch.setattr(server, "_send_message", send)
    monkeypatch.setattr(server, "_close_session", close)
    monkeypatch.setattr(server, "_start_session", start)
    out = tool("handoff_session", {"sid": SID, "prompt": "Next: PC-2.", "model": "sonnet"})
    assert [c[0] for c in calls] == ["send", "close", "start"]
    assert calls[0][1] == "/cc-tap-worker:handoff"
    assert calls[2][1] == "/w/infra" and calls[2][3] == "sonnet"
    assert "~/s/handoff.md" in calls[2][2] and calls[2][2].endswith("Next: PC-2.")
    assert out["sid"] == "session_new" and out["replaced"] == SID and out["note_file"] == "~/s/handoff.md"


def test_handoff_keeps_the_old_session_when_no_note_was_written(fake, monkeypatch):
    monkeypatch.setattr(
        server, "local_info", lambda c, sid, links, cursors, **kw: {"cwd": "/w/infra", "worktree": None}
    )
    monkeypatch.setattr(server, "_send_message", lambda *a, **k: json.dumps({"status": "idle"}))
    closed = []
    monkeypatch.setattr(server, "_close_session", lambda sid, reason: closed.append(sid))
    out = tool("handoff_session", {"sid": SID, "prompt": "Next."})
    assert out["error"]["code"] == "handoff_failed" and closed == []


def test_note_env_saves_a_section_and_refuses_a_secret(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    out = tool("note_env", {"section": "Logs", "text": "VM address is in ~/vm.txt"})
    assert out["result"] == "added" and out["bytes"] > 0
    assert "vm.txt" in (tmp_path / "notes" / "env.md").read_text()
    refused = tool("note_env", {"section": "QA", "text": "password=hunter2secret"})
    assert refused["error"]["code"] == "invalid_argument"
    assert "hunter2secret" not in (tmp_path / "notes" / "env.md").read_text()
    assert "hunter2secret" not in (tmp_path / "audit.jsonl").read_text()
