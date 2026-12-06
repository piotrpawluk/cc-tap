"""Tests for what the Stop and Notification hooks leave for cc-tap, and for tick."""

import asyncio
import json

import pytest

from cc_tap import guard, server, turns


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    return tmp_path


def hook(payload):
    return guard.run(json.dumps(payload), {})


def test_stop_hook_records_the_reply_and_says_nothing():
    out = hook(
        {
            "hook_event_name": "Stop",
            "session_id": "abc-1",
            "prompt_id": "p1",
            "last_assistant_message": "Did it.\nR: done | All good.",
            "background_tasks": [],
        }
    )
    assert out == ""
    turn = turns.read("abc-1")
    assert turn["prompt_id"] == "p1"
    assert turn["text"].endswith("R: done | All good.")


def test_stop_hook_masks_secrets():
    hook(
        {"hook_event_name": "Stop", "session_id": "abc-2", "last_assistant_message": "password=hunter2secret"}
    )
    assert "hunter2secret" not in json.dumps(turns.read("abc-2"))


def test_permission_notification_is_kept_until_the_turn_ends():
    hook(
        {
            "hook_event_name": "Notification",
            "session_id": "abc-3",
            "notification_type": "permission_prompt",
            "message": "Claude needs your permission to use Bash",
        }
    )
    assert turns.read("abc-3")["waiting"]["text"].startswith("Claude needs")
    hook({"hook_event_name": "Stop", "session_id": "abc-3", "last_assistant_message": "x"})
    assert "waiting" not in turns.read("abc-3")


def test_other_notifications_and_odd_ids_are_ignored():
    hook({"hook_event_name": "Notification", "session_id": "abc-4", "notification_type": "idle_prompt"})
    assert turns.read("abc-4") == {}
    hook({"hook_event_name": "Stop", "session_id": "../../x", "last_assistant_message": "x"})
    assert not list(turns.turns_dir().glob("../*.json"))


def session(sid, status, at="2026-12-04T10:00:00Z", preview="", pending=None):
    return {
        "sid": sid,
        "status": status,
        "last_assistant_at": at,
        "last_activity_at": at,
        "last_message_preview": preview,
        "pending": pending,
        "meta": {"jira_key": None},
    }


def tick(monkeypatch, sessions, since=""):
    monkeypatch.setattr(server, "_session_objects", lambda origin, after: (sessions, 0))
    monkeypatch.setattr(server, "_local_id", lambda sid: "")
    result = asyncio.run(server.mcp.call_tool("tick", {"since": since}))
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def test_tick_reports_only_what_changed(monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: server.model.epoch("2026-12-04T10:05:00Z"))
    a, b = "session_a", "session_b"
    first = tick(monkeypatch, [session(a, "running"), session(b, "idle")])
    assert first == {"cursor": "t1", "first": True, "running": [a]}

    assert tick(monkeypatch, [session(a, "running"), session(b, "idle")]) == {"cursor": "t1"}

    ended = session(a, "idle", at="2026-12-04T10:04:00Z", preview="R: done | mr=https://x/1 | Opened.")
    waits = session(b, "waiting_permission", pending={"text": "glab ci trigger x"})
    third = tick(monkeypatch, [ended, waits])
    assert third["cursor"] == "t2"
    assert third["done"] == [
        {"sid": a, "jira": None, "report": {"state": "done", "mr": "https://x/1", "text": "Opened."}}
    ]
    assert third["waiting"] == [{"sid": b, "jira": None, "kind": "permission", "text": "glab ci trigger x"}]
    assert "running" not in third  # the list changed to empty, and empty lists are left out

    again = tick(monkeypatch, [ended, waits], since="t1")
    assert again["done"] == third["done"]


def test_tick_marks_idle_sessions_past_the_cache_lifetime(monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: server.model.epoch("2026-12-04T12:00:00Z"))
    old = server._mark_cold(session("session_a", "idle", at="2026-12-04T10:00:00Z"), {"cache_ttl_s": 3600})
    out = tick(monkeypatch, [old])
    assert out["cold"] == ["session_a"]


def test_tick_reads_the_reply_the_stop_hook_left(monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: server.model.epoch("2026-12-04T10:05:00Z"))
    tick(monkeypatch, [session("session_a", "running")])
    hook(
        {
            "hook_event_name": "Stop",
            "session_id": "loc-a",
            "prompt_id": "p9",
            "last_assistant_message": "R: failed | No.",
        }
    )
    monkeypatch.setattr(server, "_session_objects", lambda origin, after: ([session("session_a", "idle")], 0))
    monkeypatch.setattr(server, "_local_id", lambda sid: "loc-a")
    result = asyncio.run(server.mcp.call_tool("tick", {}))
    content = result[0] if isinstance(result, tuple) else result
    assert json.loads(content[0].text)["done"][0]["report"] == {"state": "failed", "text": "No."}


def test_tick_reports_the_last_turn_of_a_session_closed_meanwhile(monkeypatch):
    clock = {"now": server.model.epoch("2026-12-04T10:05:00Z")}
    monkeypatch.setattr(server.time, "time", lambda: clock["now"])
    tick(monkeypatch, [session("session_a", "running")])
    clock["now"] += 120
    a = session("session_a", "archived", at="2026-12-04T10:06:00Z", preview="x R: done | Answered.")
    b = session("session_b", "archived", at="2026-12-04T10:06:30Z", preview="R: done | Started and closed.")
    old = session("session_c", "archived", at="2026-12-04T09:00:00Z", preview="R: done | Long ago.")
    out = tick(monkeypatch, [a, b, old])
    assert [(d["sid"], d["closed"], d["report"]["text"]) for d in out["done"]] == [
        ("session_a", True, "Answered."),
        ("session_b", True, "Started and closed."),
    ]
    assert "done" not in tick(monkeypatch, [a, b, old])


def test_a_caller_with_its_own_cursor_leaves_the_shared_one(monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: server.model.epoch("2026-12-04T10:05:00Z"))
    a = "session_a"
    tick(monkeypatch, [session(a, "running")])  # the main orchestrator: t1
    mine = tick(monkeypatch, [session(a, "running")], since="now")
    assert mine["first"] is True
    ended = session(a, "idle", at="2026-12-04T10:04:00Z", preview="R: done | Finished.")
    second = tick(monkeypatch, [ended], since=mine["cursor"])
    assert second["done"][0]["report"]["state"] == "done"
    main = tick(monkeypatch, [ended])  # still sees the turn the other caller has read
    assert main["done"] == second["done"]
    for _ in range(server.TICK_KEPT + 3):  # the shared cursor outlives the other caller's ticks
        tick(monkeypatch, [ended], since="now")
    assert tick(monkeypatch, [ended]) == {"cursor": main["cursor"]}
