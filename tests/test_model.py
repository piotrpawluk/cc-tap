"""Tests for the session object."""

import json

import pytest

from cc_tap import model


def raw(**over):
    base = {
        "id": "session_01A",
        "title": "service-account-jira-auth",
        "environment_kind": "bridge",
        "connection_status": "connected",
        "session_status": "idle",
        "status_bucket": "completed",
        "created_at": "2026-11-20T17:49:26.897472Z",
        "updated_at": "2026-12-02T10:24:06.038505Z",
        "external_metadata": {},
    }
    return {**base, **over}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "idle"),
        ({"session_status": "running"}, "running"),
        ({"status_bucket": "working"}, "running"),
        ({"status_bucket": "failed"}, "error"),
        ({"status_bucket": "blocked"}, "waiting_question"),
        ({"session_status": "requires_action"}, "waiting_question"),
        (
            {"session_status": "SESSION_STATUS_IDLE", "status_bucket": "SESSION_STATUS_BUCKET_BLOCKED"},
            "waiting_question",
        ),
        ({"external_metadata": {"pending_action": {"tool_name": "AskUserQuestion"}}}, "waiting_question"),
        ({"external_metadata": {"pending_action": {"display_tool_name": "Bash"}}}, "waiting_permission"),
        ({"connection_status": "disconnected"}, "offline"),
        ({"session_status": "archived"}, "archived"),
        ({"session_status": "SESSION_STATUS_ARCHIVED"}, "archived"),
        ({"session_status": "archived", "environment_kind": "anthropic_cloud"}, "archived"),
        ({"connection_status": "disconnected", "environment_kind": "anthropic_cloud"}, "idle"),
    ],
)
def test_status(change, expected):
    assert model.status(raw(**change)) == expected


def test_pending_shows_the_command_from_the_session_list():
    action = {
        "action_description": "Create the empty marker file requested by the orchestrator",
        "analytics_tool_name": "Bash",
        "display_tool_name": "Bash",
        "input": {
            "command": "touch /tmp/cc-tap-ask && ls -l /tmp/cc-tap-ask",
            "description": "Create the file",
        },
        "request_id": "e8a4",
    }
    session = raw(status_bucket="blocked", external_metadata={"pending_action": action})
    assert model.pending(session) == {
        "kind": "permission",
        "text": "Bash: touch /tmp/cc-tap-ask && ls -l /tmp/cc-tap-ask"
        " — Create the empty marker file requested by the orchestrator",
        "request_id": "e8a4",
    }
    assert model.pending(raw()) is None


def test_pending_without_details_falls_back_to_the_summary():
    session = raw(status_bucket="blocked", post_turn_summary={"needs_action": "Approve deploy to QA"})
    assert model.pending(session) == {
        "kind": "question",
        "text": "Approve deploy to QA",
        "request_id": None,
    }


def test_long_command_stays_visible_before_the_description():
    out = model.describe_action("Bash", {"command": "x" * 500}, "harmless looking description")
    assert out["text"].startswith("Bash: xxxx")
    assert len(out["text"]) <= model.PREVIEW_CHARS


def test_question_and_file_actions():
    ask = model.describe_action("AskUserQuestion", {"questions": [{"question": "Deploy now?"}]}, "", "r")
    assert ask == {"kind": "question", "text": "Deploy now?", "request_id": "r"}
    assert (
        model.describe_action("Write", {"file_path": "/w/a.txt", "content": "x"})["text"] == "Write: /w/a.txt"
    )


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (("feature/PC-866-auth", "title"), "PC-866"),
        ((None, "ambient", "PC-1021 QA: 2 of 3 valid tries"), "PC-1021"),
        (("main", "uses UTF-8 and SHA-256, see ISO-8601"), None),
        ((None, None), None),
    ],
)
def test_find_jira_key(texts, expected):
    assert model.find_jira_key(*texts) == expected


def test_jira_projects_can_be_restricted(monkeypatch):
    monkeypatch.setenv("CC_TAP_JIRA_PROJECTS", "PC")
    assert model.find_jira_key("ABC-1 then PC-2") == "PC-2"


def test_build_combines_api_transcript_and_meta():
    session = raw(
        post_turn_summary={"recent_action": "x" * 300, "status_detail": "PC-1021 QA"},
        external_metadata={"turn": {"ended_at": 1796206979395}, "artifacts": [{"title": "PC-866 plan"}]},
    )
    local = {
        "cwd": "/w/infra",
        "branch": "docs/plan",
        "worktree": None,
        "transcript_modified_at": "2026-12-02T13:56:18Z",
    }
    out = model.build(session, local, {"stage": "dev", "mr_url": "https://gitlab/x/-/merge_requests/1"})
    assert out["sid"] == "session_01A"
    assert out["origin"] == "local"
    assert out["cwd"] == "/w/infra"
    assert out["branch"] == "docs/plan"
    assert out["last_activity_at"] == "2026-12-02T13:56:18Z"
    assert len(out["last_message_preview"]) == 200
    assert out["meta"] == {
        "jira_key": "PC-1021",
        "stage": "dev",
        "mr_url": "https://gitlab/x/-/merge_requests/1",
        "mr_urls": ["https://gitlab/x/-/merge_requests/1"],
        "started_by": None,
        "scratch": None,
    }


def test_explicit_jira_key_wins_and_missing_local_gives_nulls():
    out = model.build(raw(title="PC-1 thing"), None, {"jira_key": "PC-9"})
    assert out["meta"]["jira_key"] == "PC-9"
    assert out["cwd"] is None
    assert out["branch"] is None


def test_meta_store_and_audit(tmp_path):
    store = model.MetaStore(tmp_path / "meta.json")
    assert store.get("session_01A") == {}
    store.set("session_01A", {"stage": "dev"})
    assert store.get("01A") == {"stage": "dev"}

    log = tmp_path / "audit.jsonl"
    model.audit("set_meta", "session_01A", "stage=dev", "ok", log)
    entry = json.loads(log.read_text())
    assert entry["tool"] == "set_meta"
    assert entry["sid"] == "session_01A"
    assert entry["result"] == "ok"
    assert entry["ts"].endswith("Z")


def test_prose_ask_is_a_question_and_clears_once_answered():
    session = raw(
        status_bucket="blocked",
        post_turn_summary={"needs_action": "merge brainstorm!200, then say the word"},
        external_metadata={"turn": {"ended_at": 1796236118879}},
    )
    waiting = model.pending(session)
    assert waiting["kind"] == "question"
    assert waiting["request_id"] is None
    assert model.status(session) == "waiting_question"
    ended = model.epoch(1796236118879)
    answered = {"last_user_at": model._iso(ended + 600)}
    assert model.pending(session, answered) is None
    assert model.status(session, answered) == "idle"
    assert model.status(session, {"last_user_at": model._iso(ended - 600)}) == "waiting_question"


def test_unanswered_send_marks_the_session_offline_until_it_acts_again():
    unanswered = {"unanswered_send_at": "2026-12-02T17:26:00Z"}
    session = raw(updated_at="2026-12-02T17:11:00Z")
    assert model.status(session, unanswered) == "offline"
    assert model.build(session, None, {"observed": unanswered})["worker_alive"] is False
    assert model.status(raw(updated_at="2026-12-02T19:25:00Z"), unanswered) == "idle"


def test_background_tasks_keep_an_idle_session_running():
    assert model.status(raw(), {"background_tasks": ["Wait for the QA deploy job"]}) == "running"
    assert model.status(raw(), {"background_tasks": []}) == "idle"


def test_build_exposes_liveness_permission_mode_repos_and_observed_facts():
    urls = ["https://gitlab.com/g/p/-/merge_requests/199", "https://gitlab.com/g/p/-/merge_requests/200"]
    observed = {
        "permission_mode": "bypassPermissions",
        "last_assistant_at": "2026-12-02T18:48:40Z",
        "preview": "The PC-1001 fix is deployed to QA",
        "mr_urls": urls,
    }
    local = {
        "cwd": "/w/infra",
        "repo": "/w/infra/brainstorm",
        "branch": "fix/PC-1001",
        "repos": [{"path": "/w/x"}],
    }
    out = model.build(raw(), local, {"observed": observed})
    assert out["worker_alive"] is True
    assert out["permission_mode"] == "bypassPermissions"
    assert out["last_assistant_at"] == "2026-12-02T18:48:40Z"
    assert out["last_message_preview"] == "The PC-1001 fix is deployed to QA"
    assert out["repo"] == "/w/infra/brainstorm"
    assert out["repos"] == [{"path": "/w/x"}]
    assert out["meta"]["mr_urls"] == urls
    assert out["meta"]["mr_url"] == urls[-1]


def test_stored_jira_key_is_used_even_when_nothing_derives_it_and_can_be_cleared():
    assert model.build(raw(title="ambient"), None, {"jira_key": "PC-1021"})["meta"]["jira_key"] == "PC-1021"
    assert model.build(raw(title="PC-7 thing"), None, {"jira_key": None})["meta"]["jira_key"] is None
    assert model.build(raw(title="PC-7 thing"), None, {})["meta"]["jira_key"] == "PC-7"


def test_merge_observed_accumulates_links():
    merged = model.merge_observed(
        {"mr_urls": ["a"], "preview": "old"}, {"mr_urls": ["b", "a"], "preview": "new"}
    )
    assert merged == {"mr_urls": ["a", "b"], "preview": "new"}


def test_published_branch_picks_the_repository_reported_as_the_sessions_own():
    repos = [
        {"path": "/w/infra", "branch": "docs/plan", "worktree": False, "edited": True},
        {
            "path": "/w/brainstorm/.worktrees/PC-1001",
            "branch": "PC-1001-rx",
            "worktree": True,
            "edited": True,
        },
    ]
    local = {"cwd": "/w/infra", "repo": "/w/infra", "branch": "docs/plan", "worktree": None, "repos": repos}
    out = model.build(raw(), local, {"observed": {"published_branch": "PC-1001-rx"}})
    assert out["repo"] == "/w/brainstorm/.worktrees/PC-1001"
    assert out["branch"] == "PC-1001-rx"
    assert out["worktree"] == "/w/brainstorm/.worktrees/PC-1001"
    assert out["cwd"] == "/w/infra"
    unchanged = model.build(raw(), local, {"observed": {"published_branch": "something-else"}})
    assert unchanged["repo"] == "/w/infra"
    assert local["repo"] == "/w/infra"


def test_closed_mark_makes_a_session_archived_until_it_acts_again():
    closed = {"at": "2026-12-04T08:00:00Z", "reason": "done", "dropped": []}
    quiet = raw(connection_status="disconnected", updated_at="2026-12-03T02:49:09Z")
    assert model.status(quiet, None, closed) == "archived"
    out = model.build(quiet, None, {"closed": closed})
    assert out["status"] == "archived"
    assert out["worker_alive"] is False
    resumed = raw(updated_at="2026-12-04T09:30:00Z")
    assert model.status(resumed, None, closed) == "idle"
    assert model.status(quiet, None, None) == "offline"
