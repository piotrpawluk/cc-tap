"""Tests for the shape of results sent to the orchestrator."""

from cc_tap import wire


def handles(tmp_path):
    return wire.HandleStore(tmp_path / "handles.json")


def session(**over):
    base = {
        "sid": "session_01A",
        "title": "PC-1 fix",
        "origin": "local",
        "status": "idle",
        "worker_alive": True,
        "permission_mode": "default",
        "cwd": "/Users/p/ws/app/.claude/worktrees/pc-1",
        "repo": "/Users/p/ws/app",
        "branch": "PC-1-fix",
        "worktree": "/Users/p/ws/app/.claude/worktrees/pc-1",
        "repos": [{"repo": "/Users/p/ws/app", "branch": "PC-1-fix"}],
        "created_at": "2026-12-03T21:14:05.123456Z",
        "last_activity_at": "2026-12-04T07:02:11Z",
        "last_assistant_at": None,
        "last_message_preview": "",
        "pending": None,
        "meta": {
            "jira_key": "PC-1",
            "stage": None,
            "mr_url": None,
            "mr_urls": [],
            "scratch": "/Users/p/.cc-tap/x",
        },
    }
    return {**base, **over}


def test_handles_are_stable_and_never_reused(tmp_path):
    store = handles(tmp_path)
    assert store.handle("session_01A") == "s1"
    assert store.handle("session_01B") == "s2"
    assert store.handle("session_01A") == "s1"
    assert handles(tmp_path).sid("s2") == "session_01B"
    assert store.sid("s9") == ""


def test_session_object_loses_defaults_empties_and_repeats(tmp_path):
    out = wire.compact(session(), handles(tmp_path).handle, home="/Users/p")
    assert out == {
        "id": "s1",
        "title": "PC-1 fix",
        "status": "idle",
        "cwd": "./.claude/worktrees/pc-1",
        "repo": "~/ws/app",
        "branch": "PC-1-fix",
        "worktree": "./.claude/worktrees/pc-1",
        "created_at": "2026-12-03T21:14Z",
        "last_activity_at": "2026-12-04T07:02Z",
        "meta": {"jira_key": "PC-1"},
    }


def test_what_is_not_default_stays(tmp_path):
    odd = session(
        status="offline",
        worker_alive=True,  # contradicts the status, so it is news
        permission_mode="auto",
        origin="cloud",
        pending={"kind": "permission", "text": "glab ci trigger qa_aoa_deploy"},
    )
    out = wire.compact(odd, handles(tmp_path).handle, home="/Users/p")
    assert out["worker_alive"] is True
    assert out["permission_mode"] == "auto"
    assert out["origin"] == "cloud"
    assert out["pending"]["text"] == "glab ci trigger qa_aoa_deploy"


def test_full_keeps_the_long_id_and_scratch(tmp_path):
    out = wire.compact(session(), handles(tmp_path).handle, home="/Users/p", full=True)
    assert out["id"] == "s1"
    assert out["sid"] == "session_01A"
    assert out["meta"]["scratch"] == "~/.cc-tap/x"


def test_top_level_empty_list_is_an_answer(tmp_path):
    out = wire.compact({"events": [], "warning": None, "sid": None}, handles(tmp_path).handle)
    assert out == {"events": []}


def test_others_are_keyed_by_handle(tmp_path):
    store = handles(tmp_path)
    out = wire.compact({"sid": "session_01A", "others": {"session_01B": {"status": "running"}}}, store.handle)
    assert out == {"id": "s1", "others": {"s2": {"status": "running"}}}


def test_text_is_not_touched(tmp_path):
    text = "ran /Users/p/ws/app/run.sh at 2026-12-04T07:02:11Z"
    assert wire.compact({"text": text}, handles(tmp_path).handle, home="/Users/p") == {"text": text}


def test_table_writes_keys_once_and_drops_unfilled_columns():
    rows = [{"id": "s1", "status": "idle", "meta": {"jira_key": "PC-1"}}, {"id": "s2", "status": "running"}]
    out = wire.table(rows, wire.SESSION_COLUMNS, wire.DEFAULT_SESSION_COLUMNS)
    assert out == {
        "cols": ["id", "status", "jira"],
        "rows": [["s1", "idle", "PC-1"], ["s2", "running", None]],
    }
    assert wire.table([], wire.SESSION_COLUMNS, ("id", "status")) == {"cols": ["id", "status"], "rows": []}


def test_handle_and_jira_key_shapes():
    assert wire.is_handle("s12") and not wire.is_handle("session_01A") and not wire.is_handle("s")
    assert wire.is_jira_key("PC-1001") and not wire.is_jira_key("pc-1") and not wire.is_jira_key("PC-")
