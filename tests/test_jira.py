"""Tests for the Jira command worker sessions use."""

import json

import pytest

from cc_tap import jira


class Response:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body
        self.content = b"x" if body is not None else b""
        self.text = json.dumps(body)

    def json(self):
        return self._body


class Session:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def request(self, method, url, json=None, auth=None, timeout=None):
        self.calls.append((method, url.split("/rest/api/2")[1], json))
        return self.answers.pop(0)


TRANSITIONS = {
    "transitions": [
        {"id": "11", "name": "Start QA", "to": {"name": "In QA"}, "fields": {}},
        {
            "id": "21",
            "name": "Testing Failed",
            "to": {"name": "Testing Failed"},
            "fields": {
                "customfield_1": {"name": "Test Environment", "required": True, "schema": {"type": "option"}},
                "customfield_2": {
                    "name": "Verified in Build",
                    "required": True,
                    "schema": {"type": "string"},
                },
            },
        },
    ]
}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("JIRA_USERNAME", "peter@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")
    return tmp_path


CONFIG = {"jira_base_url": "https://example.atlassian.net"}


def test_comment_posts_the_text_of_a_file_and_is_audited(env):
    (env / "c.md").write_text("Deployed to QA.\n")
    session = Session([Response(201, {"id": "900"})])
    out = jira.run(["comment", "pc-1", "--file", str(env / "c.md")], CONFIG, session)
    assert out == {"key": "PC-1", "comment_id": "900"}
    assert session.calls == [("POST", "/issue/PC-1/comment", {"body": "Deployed to QA."})]
    assert "comment PC-1" in (env / "audit.jsonl").read_text()


def test_transition_by_target_status_with_named_fields():
    session = Session([Response(200, TRANSITIONS), Response(204)])
    out = jira.run(
        ["transition", "PC-1", "testing failed", "--field", "Test Environment=QA",
         "--field", "Verified in Build=2.2.0-1", "--text", "Fails."],
        CONFIG,
        session,
    )  # fmt: skip
    assert out == {"key": "PC-1", "transition": "Testing Failed", "status": "Testing Failed"}
    assert session.calls[1][2] == {
        "transition": {"id": "21"},
        "fields": {"customfield_1": {"value": "QA"}, "customfield_2": "2.2.0-1"},
        "update": {"comment": [{"add": {"body": "Fails."}}]},
    }


def test_transition_names_what_is_missing_instead_of_guessing():
    with pytest.raises(jira.JiraError, match="Test Environment"):
        jira.run(["transition", "PC-1", "Testing Failed"], CONFIG, Session([Response(200, TRANSITIONS)]))
    with pytest.raises(jira.JiraError, match="Available"):
        jira.run(["transition", "PC-1", "Done"], CONFIG, Session([Response(200, TRANSITIONS)]))


def test_errors_do_not_leak_the_token_and_need_a_base_url(monkeypatch):
    session = Session([Response(401, {"message": "bad token=supersecretvalue123"})])
    with pytest.raises(jira.JiraError) as failure:
        jira.run(["comment", "PC-1", "--text", "x"], CONFIG, session)
    assert "supersecretvalue123" not in str(failure.value)
    with pytest.raises(jira.JiraError, match="jira_base_url"):
        jira.run(["get", "PC-1"], {}, Session([]))


def test_label_adds_and_removes():
    session = Session([Response(204)])
    jira.run(["label", "PC-1", "--add", "qa-verified", "--remove", "needs-qa"], CONFIG, session)
    assert session.calls[0][2] == {"update": {"labels": [{"add": "qa-verified"}, {"remove": "needs-qa"}]}}
