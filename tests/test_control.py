"""Tests for sending, waiting and starting sessions."""

import json

import pytest

from cc_tap import control

SID = "session_01A"


def assistant(uuid, text, parent=None):
    return {"uuid": uuid, "type": "assistant", "parent_tool_use_id": parent, "message": {"content": text}}


def tool_request(uuid, request_id, tool="Bash", tool_input=None):
    request = {
        "subtype": "can_use_tool",
        "tool_name": tool,
        "input": tool_input or {"command": "helm upgrade x"},
    }
    return {"uuid": uuid, "type": "control_request", "request_id": request_id, "request": request}


class Stream:
    """Events endpoint that reveals one batch of new events per poll."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.cursors = []

    def get_events_page(self, session_id, params=None):
        self.cursors.append((params or {}).get("after_id", ""))
        return {"data": self.batches.pop(0) if self.batches else [], "has_more": False}


def wait(stream, timeout_s=100, grace_s=4):
    ticks = iter(range(10_000))
    return control.wait_for_reply(
        stream, SID, "c0", timeout_s, grace_s=grace_s, sleep=lambda s: None, clock=lambda: next(ticks)
    )


def test_returns_the_reply_when_the_turn_ends():
    stream = Stream([[assistant("1", "working")], [assistant("2", "done"), {"uuid": "3", "type": "result"}]])
    assert wait(stream) == {"status": "idle", "response": "working\n\ndone", "tools_used": []}
    assert stream.cursors == ["c0", "1"]


def test_error_result_and_subagent_text():
    stream = Stream(
        [[assistant("1", "sub", parent="toolu_1"), {"uuid": "2", "type": "result", "is_error": True}]]
    )
    assert wait(stream) == {"status": "error", "response": "", "tools_used": []}


def test_unanswered_tool_request_becomes_waiting_permission():
    stream = Stream([[assistant("1", "about to deploy"), tool_request("2", "r1")]])
    out = wait(stream)
    assert out["status"] == "waiting_permission"
    assert out["pending"] == {"kind": "permission", "text": "Bash: helm upgrade x", "request_id": "r1"}
    assert out["response_so_far"] == "about to deploy"


def test_automatically_answered_request_is_not_reported():
    answered = {"uuid": "3", "type": "control_response", "response": {"request_id": "r1"}}
    stream = Stream(
        [[tool_request("2", "r1")], [answered], [assistant("4", "ok"), {"uuid": "5", "type": "result"}]]
    )
    assert wait(stream) == {"status": "idle", "response": "ok", "tools_used": []}


def test_initialize_request_is_not_a_permission_request():
    init = {"uuid": "1", "type": "control_request", "request_id": "i1", "request": {"subtype": "initialize"}}
    assert control.unanswered_requests([init]) == []


def test_question_is_reported_as_waiting_question():
    ask = tool_request("1", "r2", "AskUserQuestion", {"questions": [{"question": "Deploy to QA now?"}]})
    out = wait(Stream([[ask]]))
    assert out["status"] == "waiting_question"
    assert out["pending"]["text"] == "Deploy to QA now?"


def test_times_out_while_still_running():
    out = wait(Stream([[assistant("1", "thinking")]]), timeout_s=6)
    assert out == {"status": "running", "timed_out": True, "response_so_far": "thinking", "tools_used": []}


def test_long_reply_keeps_its_end():
    stream = Stream([[assistant("1", "a" * 9000 + "END"), {"uuid": "2", "type": "result"}]])
    response = wait(stream)["response"]
    assert len(response) <= control.RESPONSE_MAX_CHARS
    assert response.endswith("END")


def test_allowed_directories(tmp_path):
    infra = tmp_path / "infra"
    (infra / "sub").mkdir(parents=True)
    (tmp_path / "infra-secret").mkdir()
    config = {"allowed_dirs": [str(infra)]}
    assert control.resolve_allowed_dir(config, str(infra)) == str(infra.resolve())
    assert control.resolve_allowed_dir(config, str(infra / "sub")) == str((infra / "sub").resolve())
    assert control.resolve_allowed_dir(config, str(tmp_path / "infra-secret")) is None
    assert control.resolve_allowed_dir(config, str(infra / ".." / "infra-secret")) is None


def test_symlink_out_of_an_allowed_directory_is_refused(tmp_path):
    infra = tmp_path / "infra"
    infra.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (infra / "link").symlink_to(tmp_path / "elsewhere")
    assert control.resolve_allowed_dir({"allowed_dirs": [str(infra)]}, str(infra / "link")) is None


def test_start_command():
    config = {**control.DEFAULT_CONFIG, "session_settings_file": "/etc/deny.json"}
    command = control.start_command(config, "analyse PC-866", "PC-866", "default")
    assert command == [
        "claude", "--bg", "--name", "PC-866", "--remote-control", "PC-866",
        "--permission-mode", "default", "--settings", "/etc/deny.json", "--", "[orchestrator] analyse PC-866",
    ]  # fmt: skip


def test_prompt_cannot_inject_flags():
    command = control.start_command(control.DEFAULT_CONFIG, "--dangerously-skip-permissions", "t", "default")
    assert command[-2:] == ["--", "[orchestrator] --dangerously-skip-permissions"]


def test_config_file_overrides_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({"max_running": 2, "unknown": 1}))
    config = control.load_config()
    assert config["max_running"] == 2
    assert "unknown" not in config
    assert config["allowed_dirs"] == control.DEFAULT_CONFIG["allowed_dirs"]


def test_find_started_matches_title_and_time():
    raws = [
        {"id": "old", "environment_kind": "bridge", "title": "PC-1", "created_at": "2026-12-01T00:00:00Z"},
        {"id": "new", "environment_kind": "bridge", "title": "PC-1", "created_at": "2026-12-02T12:00:05Z"},
        {
            "id": "cloud",
            "environment_kind": "anthropic_cloud",
            "title": "PC-1",
            "created_at": "2026-12-02T12:00:06Z",
        },
    ]
    started = control.model.epoch("2026-12-02T12:00:00Z")
    assert control.find_started(raws, "PC-1", started)["id"] == "new"
    assert control.find_started(raws, "PC-2", started) is None


@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
def test_dangerous_permission_modes_are_not_offered(mode):
    assert mode not in control.permission_modes({"allow_auto_mode": True})


def test_auto_mode_is_opt_in():
    assert "auto" not in control.permission_modes(control.DEFAULT_CONFIG)
    assert "auto" in control.permission_modes({"allow_auto_mode": True})


def test_turn_has_ended_looks_at_the_newest_conversation_event():
    done = [{"type": "assistant"}, {"type": "result"}, {"type": "control_request"}, {"type": "system"}]
    assert control.turn_has_ended(done) is True
    assert control.turn_has_ended([{"type": "result"}, {"type": "user"}]) is False
    assert control.turn_has_ended([]) is False


def test_aborted_result_is_interrupt_evidence():
    aborted = {"type": "result", "subtype": "success", "terminal_reason": "aborted_streaming"}
    assert control.interrupt_evidence([aborted]) is True


def test_interrupt_evidence():
    own = {"type": "control_request", "request": {"subtype": "interrupt"}}
    marker = {
        "type": "user",
        "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]},
    }
    assert control.interrupt_evidence([own]) is False
    assert control.interrupt_evidence([own, {"type": "result", "subtype": "success"}]) is False
    assert control.interrupt_evidence([own, marker]) is True
    assert control.interrupt_evidence([{"type": "result", "subtype": "error_interrupted"}]) is True


def test_real_permission_request_shows_the_command_first():
    event = {
        "type": "control_request",
        "request_id": "e8a4",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "description": "",
            "input": {
                "command": "touch /tmp/cc-tap-ask && ls -l /tmp/cc-tap-ask",
                "description": "Create the empty marker file requested by the orchestrator",
            },
        },
    }
    text = control.describe_pending(event)["text"]
    assert text.startswith("Bash: touch /tmp/cc-tap-ask && ls -l /tmp/cc-tap-ask — Create the empty marker")


def test_denied_request_and_tools_are_reported_with_the_reply():
    call_bash = {
        "uuid": "1",
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Bash"}, {"type": "text", "text": "trying"}]},
    }
    denied = {
        "uuid": "3",
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": "r1",
            "response": {"behavior": "deny", "message": "Denied by user", "tool_name": "Bash"},
        },
    }
    end = {"uuid": "5", "type": "result", "subtype": "success", "is_error": False}
    stream = Stream([[call_bash, tool_request("2", "r1")], [denied], [assistant("4", "not done"), end]])
    assert wait(stream) == {
        "status": "idle",
        "response": "trying\n\nnot done",
        "tools_used": ["Bash"],
        "permission_denied": [{"text": "Bash: helm upgrade x", "message": "Denied by user"}],
    }


def tool_use(uuid, tool_id, command):
    block = {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}
    return {"uuid": uuid, "type": "assistant", "message": {"content": [block]}}


def tool_result(uuid, tool_id, text):
    block = {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "content": text}
    return {"uuid": uuid, "type": "user", "message": {"content": [block]}}


def test_call_stopped_by_a_deny_rule_is_reported_as_blocked():
    events = [
        tool_use("1", "t1", "echo prod_aoa_deploy"),
        tool_result("2", "t1", "Permission to use Bash with command echo prod_aoa_deploy has been denied."),
        tool_use("3", "t2", "ls"),
        tool_result("4", "t2", "README.md"),
        assistant("5", "blocked"),
        {"uuid": "6", "type": "result"},
    ]
    out = wait(Stream([events]))
    assert out["status"] == "idle"
    assert out["tools_blocked"] == [
        {
            "text": "Bash: echo prod_aoa_deploy",
            "message": "Permission to use Bash with command echo prod_aoa_deploy has been denied.",
        }
    ]


def test_waiting_through_a_permission_request_until_the_turn_ends():
    denied = {
        "uuid": "3",
        "type": "control_response",
        "response": {"request_id": "r1", "response": {"behavior": "deny"}},
    }
    stream = Stream(
        [[], [], [], [], [], [denied, assistant("4", "skipped"), {"uuid": "5", "type": "result"}]]
    )
    ticks = iter(range(10_000))
    out = control.wait_for_reply(
        stream,
        SID,
        "c0",
        100,
        sleep=lambda s: None,
        clock=lambda: next(ticks),
        initial_events=[tool_request("2", "r1")],
        stop_on_pending=False,
    )
    assert out["status"] == "idle"
    assert out["permission_denied"] == [{"text": "Bash: helm upgrade x", "message": ""}]


def test_timeout_while_a_request_is_waiting_says_so():
    ticks = iter(range(10_000))
    out = control.wait_for_reply(
        Stream([]),
        SID,
        "c0",
        5,
        sleep=lambda s: None,
        clock=lambda: next(ticks),
        initial_events=[tool_request("2", "r1")],
        stop_on_pending=False,
    )
    assert out["status"] == "waiting_permission"
    assert out["timed_out"] is True
    assert out["pending"]["request_id"] == "r1"


def test_turn_that_already_ended_returns_at_once():
    stream = Stream([])
    out = wait_initial(stream, [assistant("1", "done"), {"uuid": "2", "type": "result"}])
    assert out["status"] == "idle"
    assert out["response"] == "done"
    assert stream.cursors == []


def wait_initial(stream, initial):
    ticks = iter(range(10_000))
    return control.wait_for_reply(
        stream, SID, "c0", 100, sleep=lambda s: None, clock=lambda: next(ticks), initial_events=initial
    )


def test_current_turn_starts_after_the_newest_typed_message():
    typed = {"type": "user", "message": {"content": "go"}}
    events = [typed, assistant("1", "a"), typed, tool_use("2", "t", "ls"), tool_result("3", "t", "ok")]
    assert [e.get("uuid") for e in control.current_turn(events)] == ["2", "3"]


def test_call_stopped_by_the_guard_hook_is_reported_as_blocked():
    reason = (
        "Blocked by cc-tap: prod_aoa_deploy is a production deploy, and only Peter deploys to production."
    )
    events = [tool_use("1", "t1", "glab ci trigger prod_aoa_deploy"), tool_result("2", "t1", reason)]
    assert control.blocked_tools(events) == [
        {"text": "Bash: glab ci trigger prod_aoa_deploy", "message": reason}
    ]


def test_call_refused_by_the_user_is_not_listed_as_blocked_by_policy():
    refusal = "The user doesn't want to proceed with this tool use. The tool use was rejected."
    answer = {"behavior": "deny", "message": "Denied by user", "toolUseID": "t1"}
    events = [
        tool_use("1", "t1", "glab ci trigger 4711"),
        tool_request("2", "r1", tool_input={"command": "glab ci trigger 4711"}),
        {"uuid": "3", "type": "control_response", "response": {"request_id": "r1", "response": answer}},
        tool_result("4", "t1", refusal),
    ]
    assert control.blocked_tools(events) == []
    assert control.denials(events) == [{"text": "Bash: glab ci trigger 4711", "message": "Denied by user"}]


def test_blocked_message_drops_the_hook_prefix_and_ends_on_a_word():
    reason = "PreToolUse:Bash hook error: Blocked by cc-tap: " + "word " * 100
    events = [tool_use("1", "t1", "echo prod_aoa_deploy"), tool_result("2", "t1", reason)]
    message = control.blocked_tools(events)[0]["message"]
    assert message.startswith("Blocked by cc-tap: word")
    assert message.endswith("word …")
    assert len(message) <= 302


def with_meta(event, tool_id, **meta):
    return {**event, "tool_result_meta": [{"id": tool_id, **meta}]}


HOOK = {
    "non_execution_kind": "permission-rule",
    "permission_decision": {"decision": "reject", "reason_type": "hook", "source": "hook"},
    "refused_by": "hook",
}
USER = {
    "non_execution_kind": "user-rejected",
    "permission_decision": {"decision": "reject", "source": "user_reject"},
    "user_feedback": "Denied by user",
}
ACCEPTED = {"permission_decision": {"decision": "accept", "reason_type": "rule", "source": "config"}}


def test_stated_permission_decision_decides_the_outcome_whatever_the_wording():
    events = [
        tool_use("1", "t1", "echo prod_aoa_deploy"),
        with_meta(tool_result("2", "t1", "nope"), "t1", **HOOK),
        tool_use("3", "t2", "glab ci trigger 4711"),
        with_meta(tool_result("4", "t2", "no thanks"), "t2", **USER),
        tool_use("5", "t3", "cat notes.txt"),
        with_meta(
            tool_result("6", "t3", "permission was denied by the admin, says the file"), "t3", **ACCEPTED
        ),
    ]
    events[5]["message"]["content"][0]["is_error"] = False
    assert control.tool_outcomes(events) == {"t1": "blocked", "t2": "denied", "t3": "ok"}
    assert control.blocked_tools(events) == [
        {"text": "Bash: echo prod_aoa_deploy", "message": "nope", "by": "hook"}
    ]


def test_real_hook_block_is_attributed_to_the_hook():
    reason = "PreToolUse:Bash hook error: Blocked by cc-tap: prod_aoa_deploy is a production deploy."
    events = [
        tool_use("1", "t1", "echo prod_aoa_deploy"),
        with_meta(tool_result("2", "t1", reason), "t1", **HOOK),
    ]
    blocked = control.blocked_tools(events)
    assert blocked[0]["by"] == "hook"
    assert blocked[0]["message"].startswith("Blocked by cc-tap")


def test_wording_is_still_used_when_the_api_states_no_decision():
    events = [
        tool_use("1", "t1", "echo prod_aoa_deploy"),
        tool_result("2", "t1", "Permission to use Bash has been denied."),
    ]
    assert control.tool_outcomes(events) == {"t1": "blocked"}
    assert "by" not in control.blocked_tools(events)[0]


def tasks_changed(uuid, *descriptions, ambient=False):
    tasks = [{"task_id": f"b{i}", "description": d, "ambient": ambient} for i, d in enumerate(descriptions)]
    return {"uuid": uuid, "type": "system", "subtype": "background_tasks_changed", "tasks": tasks}


def result(uuid):
    return {"uuid": uuid, "type": "result"}


def test_turn_that_ends_with_a_background_task_is_not_over():
    first = [
        assistant("1", "waiting for the pipeline"),
        tasks_changed("2", "Wait for the tag pipeline"),
        result("3"),
    ]
    stream = Stream([first, [], [tasks_changed("4"), assistant("5", "deployed"), result("6")]])
    out = wait(stream)
    assert out["status"] == "idle"
    assert out["response"] == "waiting for the pipeline\n\ndeployed"


def test_timeout_during_a_background_task_reports_running_with_the_task():
    stream = Stream(
        [[assistant("1", "waiting"), tasks_changed("2", "Wait for the QA deploy job"), result("3")]]
    )
    out = wait(stream, timeout_s=8)
    assert out["status"] == "running"
    assert out["timed_out"] is True
    assert out["background_tasks"] == ["Wait for the QA deploy job"]


def test_ambient_tasks_do_not_keep_a_turn_open():
    watcher = tasks_changed("1", "live updates for artifact", ambient=True)
    assert wait(Stream([[watcher, assistant("2", "ok"), result("3")]]))["status"] == "idle"


def test_tasks_that_finish_without_a_new_turn_end_the_wait():
    stream = Stream(
        [[tasks_changed("1", "sleep"), assistant("2", "started"), result("3")], [tasks_changed("4")]]
    )
    out = wait(stream, timeout_s=200)
    assert out["status"] == "idle"
    assert out["response"] == "started"


def test_no_sign_of_life_ends_the_wait_early_and_says_so():
    ticks = iter(range(10_000))
    stream = Stream([])
    out = control.wait_for_reply(
        stream, SID, "c0", 500, sleep=lambda s: None, clock=lambda: next(ticks), pickup_timeout_s=10
    )
    assert out["no_worker_activity"] is True
    assert out["timed_out"] is True
    assert len(stream.cursors) < 12


def test_client_queries_are_not_a_sign_of_life():
    query = {"uuid": "1", "type": "control_request", "request": {"subtype": "get_context_usage"}}
    typed = {"uuid": "2", "type": "user", "message": {"content": "[orchestrator] go"}}
    assert control.from_worker(query) is False
    assert control.from_worker(typed) is False
    assert control.from_worker(tool_result("3", "t1", "ok")) is True
    assert control.from_worker(tool_request("4", "r1")) is True


def test_wait_for_any_returns_the_first_session_to_finish():
    ticks = iter(range(10_000))
    streams = {
        "a": [[assistant("1", "slow")], [], [result("2")]],
        "b": [[assistant("3", "fast")], [result("4")]],
    }

    class Multi:
        def get_events_page(self, session_id, params=None):
            batches = streams[session_id]
            return {"data": batches.pop(0) if batches else [], "has_more": False}

    watchers = {sid: control.TurnWatcher("c0", clock=lambda: next(ticks)) for sid in streams}
    sid, out = control.wait_for_any(Multi(), watchers, 100, sleep=lambda s: None, clock=lambda: next(ticks))
    assert sid == "b"
    assert out["response"] == "fast"


def test_wait_for_any_gives_up_after_the_timeout():
    ticks = iter(range(10_000))
    watchers = {"a": control.TurnWatcher("c0", clock=lambda: next(ticks))}
    waited = control.wait_for_any(Stream([]), watchers, 5, sleep=lambda s: None, clock=lambda: next(ticks))
    assert waited == (None, None)


def test_observe_reads_facts_from_events():
    events = [
        {"type": "system", "subtype": "status", "permissionMode": "bypassPermissions"},
        {"type": "user", "created_at": "t1", "message": {"content": "[orchestrator] open the MR"}},
        {
            **assistant("1", "Opened  https://gitlab.com/g/p/-/merge_requests/199 for review."),
            "created_at": "t2",
        },
        tasks_changed("2", "Wait for CI"),
    ]
    seen = control.observe(events)
    assert seen["permission_mode"] == "bypassPermissions"
    assert seen["last_user_at"] == "t1"
    assert seen["last_assistant_at"] == "t2"
    assert seen["preview"] == "Opened https://gitlab.com/g/p/-/merge_requests/199 for review."
    assert seen["mr_urls"] == ["https://gitlab.com/g/p/-/merge_requests/199"]
    assert seen["background_tasks"] == ["Wait for CI"]
    assert seen["turn_open"] is True


def test_published_links_win_over_mentioned_ones():
    url = "https://gitlab.com/g/p/-/merge_requests/200"
    published = {"type": "system", "subtype": "code_change_published", "url": url}
    events = [assistant("1", "see https://gitlab.com/g/other/-/merge_requests/7"), published]
    assert control.observe(events)["mr_urls"] == [url]
    assert control.observe([{"type": "result"}]) == {"turn_open": False}


def test_session_that_is_working_without_events_is_not_given_up():
    ticks = iter(range(10_000))
    stream = Stream([[] for _ in range(30)] + [[assistant("1", "a very long essay"), result("2")]])
    out = control.wait_for_reply(
        stream,
        SID,
        "c0",
        500,
        sleep=lambda s: None,
        clock=lambda: next(ticks),
        pickup_timeout_s=10,
        is_working=lambda: True,
    )
    assert out["status"] == "idle"
    assert out["response"] == "a very long essay"


def test_published_change_gives_the_link_and_the_branch():
    event = {
        "type": "system",
        "subtype": "code_change_published",
        "action": "created",
        "provider": "gitlab",
        "repo": "drfirst/peerson/brainstorm",
        "branch": "PC-1001-rx-notice-only-on-prescribe-request",
        "identifier": "199",
        "url": "https://gitlab.com/drfirst/peerson/brainstorm/-/merge_requests/199",
    }
    seen = control.observe([event])
    assert seen["mr_urls"] == ["https://gitlab.com/drfirst/peerson/brainstorm/-/merge_requests/199"]
    assert seen["published_branch"] == "PC-1001-rx-notice-only-on-prescribe-request"
    assert seen["published_repo"] == "drfirst/peerson/brainstorm"


def typed(uuid, text):
    return {"uuid": uuid, "type": "user", "message": {"content": text}}


def test_undelivered_messages_are_those_after_the_last_sign_of_life():
    events = [
        typed("m1", "[orchestrator] deploy to QA"),
        assistant("a1", "deployed"),
        result("r1"),
        typed("m2", "[orchestrator] now tag and deploy feed-ui"),
        {"uuid": "q", "type": "control_request", "request": {"subtype": "get_context_usage"}},
        typed("m3", "a note Peter typed himself"),
        typed("m4", "[orchestrator] and run the QA checks"),
    ]
    waiting = control.undelivered_messages(events, control.DEFAULT_CONFIG)
    assert waiting == [
        {"message_id": "m2", "text": "[orchestrator] now tag and deploy feed-ui"},
        {"message_id": "m4", "text": "[orchestrator] and run the QA checks"},
    ]
    assert control.undelivered_messages(events[:3], control.DEFAULT_CONFIG) == []


def test_background_id_is_read_from_the_launch_output():
    assert control.background_id("backgrounded · e1e77810\n  claude attach e1e77810") == "e1e77810"
    assert (
        control.background_id("Starting background service…\nbackgrounded · 7c5dcf5d my-name") == "7c5dcf5d"
    )
    assert control.background_id("something else") == ""


def test_find_background_id_matches_transcript_id_then_unique_title(monkeypatch):
    listing = [
        {"id": "e1e77810", "name": "probe", "sessionId": "aaa"},
        {"id": "7c5dcf5d", "name": "other", "sessionId": "c9d24809"},
        {"id": "11111111", "name": "twin"},
        {"id": "22222222", "name": "twin"},
    ]

    class Done:
        stdout = json.dumps(listing)

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: Done())
    config = {"claude_bin": "claude"}
    assert control.find_background_id(config, "c9d24809", "probe") == "7c5dcf5d"
    assert control.find_background_id(config, "unknown", "probe") == "e1e77810"
    assert control.find_background_id(config, "unknown", "twin") == ""  # two sessions share the title
    assert control.find_background_id(config, "unknown", "missing") == ""


def test_slash_command_is_sent_without_the_sender_tag():
    config = {"sender_tag": "[orchestrator]"}
    assert control.tagged(config, "/compact keep the MR state") == "/compact keep the MR state"
    assert control.tagged(config, "  /effort low") == "/effort low"
    assert control.tagged(config, "deploy to QA") == "[orchestrator] deploy to QA"


def test_parse_report_reads_state_keys_and_sentence():
    text = "Work done.\n\nR: done | branch=PC-1-fix | pipeline=passed | All green."
    assert control.parse_report(text) == {
        "state": "done",
        "branch": "PC-1-fix",
        "pipeline": "passed",
        "text": "All green.",
    }
    assert control.parse_report("R: blocked | glab is denied by the guard") == {
        "state": "blocked",
        "text": "glab is denied by the guard",
    }
    assert control.parse_report("R: done") == {"state": "done"}


def test_parse_report_needs_the_last_line_and_a_known_state():
    assert control.parse_report("R: done | ok\nand then more prose") is None
    assert control.parse_report("R: finished | ok") is None
    assert control.parse_report("no report here") is None
    assert control.parse_report("") is None


def test_parse_report_keeps_urls_with_equals_signs_whole():
    report = control.parse_report("R: done | mr=https://g/x?a=b | file=~/s/out.md | See file.")
    assert report["mr"] == "https://g/x?a=b" and report["file"] == "~/s/out.md"


def test_start_command_with_worker_flags_replaces_the_settings_file():
    config = {**control.DEFAULT_CONFIG, "session_settings_file": "/etc/deny.json"}
    command = control.start_command(config, "go", "T", "default", ["--model", "opus"])
    assert "/etc/deny.json" not in command
    assert command[-4:] == ["--model", "opus", "--", "[orchestrator] go"]


def test_parse_report_takes_the_sentence_from_any_position():
    report = control.parse_report("R: blocked | Refused to run it | next=Peter approves an exception")
    assert report == {"state": "blocked", "text": "Refused to run it", "next": "Peter approves an exception"}


def test_not_applied_names_only_what_differs():
    init = {"model": "claude-haiku-5-5", "effort": "medium", "permissionMode": "default"}
    assert control.not_applied(init, "haiku", "low", "default") == {"effort": "medium"}
    assert control.not_applied({"model": "claude-opus-5-5"}, "haiku", "low", "default") == {
        "model": "claude-opus-5-5"
    }
    assert control.not_applied({}, "haiku", "low", "default") == {}


def test_parse_report_loose_finds_the_line_in_a_squeezed_preview():
    preview = "ready R: done | file=~/x.md | Scratch directory noted"
    assert control.parse_report(preview) is None
    assert control.parse_report(preview, loose=True) == {
        "state": "done",
        "file": "~/x.md",
        "text": "Scratch directory noted",
    }
    assert control.parse_report("The R: value is done", loose=True) is None


def test_parse_report_keeps_stale_and_jira_keys():
    report = control.parse_report(
        "R: partial | stale=VM address moved to 10.0.0.9 | jira=~/s/c.md | Deployed."
    )
    assert report == {
        "state": "partial",
        "stale": "VM address moved to 10.0.0.9",
        "jira": "~/s/c.md",
        "text": "Deployed.",
    }
