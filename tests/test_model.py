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
        ({"status_bucket": "blocked"}, "waiting_permission"),
        ({"session_status": "requires_action"}, "waiting_permission"),
        ({"external_metadata": {"pending_action": {"tool_name": "AskUserQuestion"}}}, "waiting_question"),
        ({"connection_status": "disconnected"}, "offline"),
        ({"session_status": "archived"}, "offline"),
        ({"session_status": "archived", "environment_kind": "anthropic_cloud"}, "archived"),
        ({"connection_status": "disconnected", "environment_kind": "anthropic_cloud"}, "idle"),
    ],
)
def test_status(change, expected):
    assert model.status(raw(**change)) == expected


def test_pending_describes_what_is_waited_for():
    session = raw(
        status_bucket="blocked",
        post_turn_summary={"needs_action": "Approve: helm upgrade on QA"},
        external_metadata={"pending_action": {"tool_name": "Bash", "request_id": "r1"}},
    )
    assert model.pending(session) == {
        "kind": "permission",
        "text": "Approve: helm upgrade on QA",
        "request_id": "r1",
    }
    assert model.pending(raw()) is None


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
        "started_by": None,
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
