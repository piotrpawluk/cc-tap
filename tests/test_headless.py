"""Sessions run turn by turn with `claude -p`: a stand-in program plays Claude Code."""

import asyncio
import json
import stat
import sys
import time

import pytest

from cc_tap import guard, headless, server

FAKE = r"""
import json, os, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects", "p")
os.makedirs(base, exist_ok=True)
log = os.path.join(base, sid + ".jsonl")
turns = sum(1 for line in open(log)) // 2 if os.path.exists(log) else 0
if "--resume" in args and not os.path.exists(log):
    sys.stderr.write("No conversation found with session ID " + sid)
    sys.exit(1)
if "FAKE_SLEEP" in prompt:
    time.sleep(60)
if "FAKE_CRASH" in prompt:
    sys.stderr.write("boom: not logged in")
    sys.exit(2)
if "FAKE_LIMIT" in prompt:
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "result": "You've hit your session limit", "session_id": sid}))
    sys.exit(1)
reply = "turn %d in %s said %s" % (turns + 1, os.getcwd(), prompt[-40:])
reply += "\n\nR: done | file=/tmp/note.md | Finished."
with open(log, "a") as f:
    user = {"type": "user", "uuid": "u%d" % turns, "timestamp": "t", "message": {"content": prompt}}
    f.write(json.dumps(user) + "\n")
    f.write(json.dumps({"type": "assistant", "uuid": "a%d" % turns, "timestamp": "t",
                        "message": {"content": [{"type": "text", "text": reply}]}}) + "\n")
denials = [{"tool_name": "Bash"}] if "FAKE_DENY" in prompt else []
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": reply,
                  "session_id": sid, "total_cost_usd": 0.01, "permission_denials": denials}))
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    work = tmp_path / "repo"
    work.mkdir()
    program = tmp_path / "claude"
    program.write_text(f"#!{sys.executable}\n{FAKE}")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    config = {
        "claude_bin": str(program),
        "allowed_dirs": [str(work)],
        "worker_setup": False,
        "allow_auto_mode": True,
        "accounts": {
            "work": {"config_dir": str(tmp_path / "claude-work"), "mode": "local"},
            "private": {"mode": "remote"},
        },
        "default_account": "work",
    }
    (state / "config.json").write_text(json.dumps(config))
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(state))
    monkeypatch.setattr(server, "_raw_sessions", lambda: [])
    monkeypatch.setattr(server, "link_many", lambda client, raws, links, cursors: ({}, 0))
    monkeypatch.setattr(server, "_get_client", lambda: None)
    monkeypatch.setattr(server, "_enrich", lambda raws: None)
    monkeypatch.setattr(server, "COMPACT", False)
    monkeypatch.setattr(server, "LOCAL_START_CHECK_S", 0.6)
    return {"state": state, "work": str(work), "config": config}


def tool(name, args):
    result = asyncio.run(server.mcp.call_tool(name, args))
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def start(home, prompt="first task", **more):
    return tool("start_session", {"cwd": home["work"], "prompt": prompt, "permission_mode": "auto", **more})


def finished(sid):
    out = tool("wait_any", {"sids": [sid], "wait": True, "timeout_s": 20})
    assert out["sid"] == sid, out
    return out


def test_a_session_starts_under_the_default_account_and_reports_its_turn(home):
    started = start(home, title="PC-1 work", jira_key="PC-1")
    sid = started["sid"]
    assert sid.startswith("local_") and started["account"] == "work" and started["meta"]["jira_key"] == "PC-1"
    out = finished(sid)
    assert (
        out["status"] == "idle"
        and out["report"]["state"] == "done"
        and out["report"]["file"] == "/tmp/note.md"
    )
    assert "turn 1" in out["response"] and home["work"] in out["response"]
    record = headless.load(sid)
    assert record["config_dir"].endswith("claude-work") and "pid" not in record


def test_the_next_message_resumes_the_same_conversation(home):
    sid = start(home)["sid"]
    finished(sid)
    out = tool("send_message", {"sid": sid, "text": "second task FAKE_DENY", "wait": True, "timeout_s": 20})
    assert out["status"] == "idle" and "turn 2" in out["response"]
    assert out["permission_denied"] == ["Bash"]  # nobody could be asked, so the call was refused
    read = tool("read_session", {"sid": sid, "last_n": 10})
    assert [e["role"] for e in read["events"]] == ["user", "assistant", "user", "assistant"]
    assert "second task" in read["events"][2]["text"]
    seen = tool("get_session", {"sid": sid})
    assert seen["turns"] == 2 and seen["local"]["transcript"].endswith(f"{headless.key(sid)}.jsonl")


def test_a_running_session_is_busy_and_can_be_interrupted(home):
    sid = start(home, prompt="FAKE_SLEEP now")["sid"]
    assert tool("get_session", {"sid": sid})["status"] == "running"
    assert tool("send_message", {"sid": sid, "text": "more"})["error"]["code"] == "busy"
    assert tool("close_session", {"sid": sid})["error"]["code"] == "busy"
    stopped = tool("interrupt_session", {"sid": sid})
    assert stopped["stopped"] is True and stopped["status"] == "idle"
    assert tool("close_session", {"sid": sid, "reason": "test"})["status"] == "archived"
    assert tool("send_message", {"sid": sid, "text": "more"})["error"]["code"] == "closed"


def test_a_usage_limit_is_told_apart_from_other_failures(home):
    sid = start(home)["sid"]
    finished(sid)
    hit = tool("send_message", {"sid": sid, "text": "FAKE_LIMIT please", "wait": True, "timeout_s": 20})
    assert hit["status"] == "error" and hit["limit"] is True and "handoff_session" in hit["note"]
    crashed = tool("send_message", {"sid": sid, "text": "FAKE_CRASH please", "wait": True, "timeout_s": 20})
    assert crashed["status"] == "error" and "limit" not in crashed and "not logged in" in crashed["response"]


def test_a_start_that_fails_at_once_is_an_error(home):
    out = start(home, prompt="FAKE_CRASH at once")
    assert out["error"]["code"] == "bridge_error" and "not logged in" in out["error"]["message"]


def test_tick_and_board_show_these_sessions_beside_the_others(home):
    first = tool("tick", {"since": ""})
    sid = start(home, title="Local one")["sid"]
    finished(sid)
    done = tool("tick", {"since": first["cursor"]})["done"]
    assert done[0]["sid"] == sid and done[0]["report"]["state"] == "done"
    tool("send_message", {"sid": sid, "text": "FAKE_LIMIT", "wait": True, "timeout_s": 20})
    errors = tool("tick", {"since": ""})["errors"]
    assert errors[0]["sid"] == sid and errors[0]["limit"] is True
    assert errors[0]["account"] == "work"
    board = tool("board", {})["rows"]
    assert board[0]["sid"] == sid and board[0]["account"] == "work"
    rows = tool("list_sessions", {})["sessions"]
    assert rows[0]["sid"] == sid and rows[0]["account"] == "work"


def test_handoff_moves_the_work_to_a_new_session_of_the_same_account(home):
    sid = start(home, title="PC-2 work")["sid"]
    finished(sid)
    out = tool("handoff_session", {"sid": sid, "prompt": "Next part."})
    assert out["sid"].startswith("local_") and out["sid"] != sid and out["note_file"] == "/tmp/note.md"
    assert out["account"] == "work" and tool("get_session", {"sid": sid})["status"] == "archived"
    assert "/tmp/note.md" in finished(out["sid"])["response"]


def test_accounts_are_checked_before_anything_starts(home):
    assert start(home, account="nobody")["error"]["code"] == "invalid_argument"
    sid = start(home)["sid"]
    finished(sid)
    refused = tool("handoff_session", {"sid": sid, "prompt": "x", "account": "nobody", "note": False})
    assert refused["error"]["code"] == "invalid_argument"
    assert tool("get_session", {"sid": sid})["status"] == "idle"  # nothing was closed
    with pytest.raises(ValueError, match="mode 'local'"):
        headless.accounts({"accounts": {"x": {"config_dir": "~/.other", "mode": "remote"}}})


def test_guard_logs_under_the_session_id(home):
    sid = start(home)["sid"]
    finished(sid)
    assert guard._api_session(headless.key(sid)) == sid
    assert guard._api_session("0000") == ""


def test_wait_any_times_out_while_a_turn_runs(home):
    sid = start(home, prompt="FAKE_SLEEP long")["sid"]
    began = time.monotonic()
    out = tool("wait_any", {"sids": [sid], "timeout_s": 2})
    assert out["timed_out"] is True and time.monotonic() - began < 10
    tool("interrupt_session", {"sid": sid})


def test_the_guide_names_the_accounts(home):
    result = asyncio.run(server.mcp.call_tool("guide", {}))
    content = result[0] if isinstance(result, tuple) else result
    assert "work (claude -p), private (Remote Control); default work" in content[0].text
