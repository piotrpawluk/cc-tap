"""Tests for the PreToolUse guard hook."""

import json

import pytest

from cc_tap import control, guard

CONFIG = control.DEFAULT_CONFIG


def decision(command):
    return guard.decide(command, CONFIG)[0]


@pytest.mark.parametrize(
    "command",
    [
        "glab ci trigger prod_aoa_deploy",
        "glab ci trigger PROD_AOA_DEPLOY -b main",
        'glab ci trigger "prod_aoa_deploy"',
        "glab ci trigger pro\\d_aoa_deploy",
        "cd ../brainstorm && glab ci trigger prod_aoa_deploy",
        "JOB=prod_aoa_deploy; glab ci trigger $JOB",
        "echo prod_aoa_deploy",
        "glab ci trigger qa_aoa_deploy && glab ci trigger prod_aoa_deploy",
        "curl -X POST https://gitlab.example.com/api/v4/projects/1/jobs/2/play",
        "glab api -X POST projects/1/jobs/2/play",
        "curl -F token=x https://gitlab.example.com/api/v4/projects/1/trigger/pipeline",
        "glab mr merge 12",
        "cd ../brainstorm && glab mr merge 12 --squash",
        "glab api -X PUT projects/1/merge_requests/12/merge",
    ],
)
def test_production_deploys_and_merges_are_denied(command):
    assert decision(command) == guard.DENY


@pytest.mark.parametrize(
    "command",
    [
        # reads through the API
        "glab api projects/x%2Fy/merge_requests/45/discussions",
        "glab api projects/1/pipelines",
        "glab api -X GET projects/1/jobs/2",
        "glab api graphql -f query='query { project(fullPath:\"x/y\") { id } }'",
        # talking on a merge request
        "glab api -X POST projects/x%2Fy/merge_requests/45/discussions -f body=ok",
        "glab api projects/x%2Fy/merge_requests/45/notes -f body='please run glab mr merge later'",
        "glab api -X PUT projects/1/merge_requests/45/discussions/abc/notes/9 -f body=fixed",
        # help and read-only pipeline commands
        "glab ci trigger --help",
        "glab ci retry -h",
        "glab ci status",
        "glab ci view",
        "glab ci trace 18581953982",
        "glab ci list -R drfirst/peerson/brainstorm",
        # QA and staging deploys, with any flags
        "glab ci trigger qa_aoa_deploy",
        "glab ci trigger stg_aoa_deploy -b main",
        "glab ci trigger qa_aoa_deploy -p 3149169974 -R drfirst/peerson/mcp-web-search",
        "cd ../brainstorm && glab ci trigger -b feature/PC-866 qa_aoa_deploy",
        "cd /w/b && git fetch origin --tags && glab ci trigger qa_aoa_deploy --branch x 2>&1 | tail -5",
        # merge request work
        "glab mr create --fill",
        "glab mr view 12",
        "glab mr note 12 -m 'done'",
        # snapshot tags
        "git tag snapshot/main_20261203-2/2.2.0 abc123 && git push origin snapshot/main_20261203-2/2.2.0",
        "git tag snapshot/main_20261203-2/2.2.0 abc123",
        # loops over harmless or allowed commands
        "cd /w/x && git fetch origin && for n in 1 2; do glab api projects/1/jobs/$n; done",
        "for mr in 22 23; do glab mr view $mr; sleep 2; done",
    ],
)
def test_routine_work_is_allowed_without_asking(command):
    assert decision(command) == guard.ALLOW


@pytest.mark.parametrize(
    "command",
    [
        "curl -s https://gitlab.example.com/api/v4/projects/1/pipelines",
        "git push origin feature/PC-866",
        "git push origin main",
        "curl -X POST https://example.com/hook -d x=1",
        "ls -la && pytest -q",
        "echo stg_aoa_deploy",
        "glab auth status",
        "glab ci status && rm -rf build",
        "glab ci trigger qa_aoa_deploy && python3 deploy.py",
        "git tag -d snapshot/main_1/2.2.0",
        "git push --force origin snapshot/main_1/2.2.0",
        "git push origin snapshot/main_1/2.2.0 main",
    ],
)
def test_other_commands_are_left_to_the_normal_permission_flow(command):
    assert decision(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "glab ci trigger 123456",
        "glab ci trigger",
        "glab ci retry 123456",
        "glab ci run -b main",
        "glab ci trigger -b main",
        "glab ci trigger some_other_job",
        "glab api -X DELETE projects/x%2Fy/merge_requests/45/notes/9",
        "glab api projects/1/variables -f key=X -f value=y",
        "glab api graphql -F query=@query.graphql",
        "glab mr approve 45",
        "glab mr close 45",
        "curl -X POST https://gitlab.com/api/v4/projects/1/issues -d title=x",
        "glab ci status && glab ci retry 5",
    ],
)
def test_ambiguous_triggers_and_other_writes_ask_the_user(command):
    assert decision(command) == guard.ASK


@pytest.mark.parametrize(
    "command",
    [
        "glab ci trigger prod_aoa_deploy -p 1",
        "glab ci trigger qa_aoa_deploy -p 1 && glab ci trigger prod_aoa_deploy -p 1",
        "glab mr merge 45",
        "glab mr merge --help",  # the denials are checked before the allowance for help
        "glab api -X PUT projects/x%2Fy/merge_requests/45/merge",
        "glab api -X POST projects/x%2Fy/jobs/123/play",
        "glab api graphql -f query='mutation { mergeRequestAccept(input: {}) { errors } }'",
        "glab api -X POST projects/1/pipeline -f ref=main",
        "glab api projects/1/pipelines -f ref=main",
        "glab api -X POST projects/1/trigger/pipeline -f token=x",
        "curl --request POST https://gitlab.example.com/api/v4/projects/1/pipeline",
        # every way of wrapping a command is looked into
        "sh -c 'glab mr merge 45'",
        'bash -c "cd x && glab api -X POST projects/1/jobs/2/play"',
        "echo 45 | xargs glab mr merge",
        "echo 45 | xargs -I{} glab mr merge {}",
        "eval 'glab mr merge 45'",
        "(cd x; glab mr merge 45)",
        "echo $(glab mr merge 45)",
        "echo `glab mr merge 45`",
        "glab ci status; glab mr merge 45",
        "glab ci status\nglab mr merge 45",
        "env GITLAB_HOST=x glab mr merge 45",
        "sudo /usr/local/bin/glab mr merge 45",
        "if true; then glab mr merge 45; fi",
        "cd /w/x && git fetch origin && for n in 1 2; do glab api projects/1/jobs/$n; glab mr merge 45; done",
        "cd /w/x && git fetch && glab api projects/1/pipelines && glab api -X POST projects/1/jobs/2/play",
        "for id in 1 2; do glab api -X POST projects/1/jobs/$id/play; done",
    ],
)
def test_merges_and_pipeline_starts_are_denied_however_they_are_wrapped(command):
    assert decision(command) == guard.DENY


@pytest.mark.parametrize(
    "command",
    [
        "echo 'glab mr merge 45'",
        "glab mr note 45 -m 'next step: glab mr merge'",
        "git commit -m 'docs: explain jobs/1/play and trigger/pipeline'",
        "grep -n 'merge_requests/45/merge' notes.md",
        "glab ci status # then glab mr merge 45",
    ],
)
def test_words_inside_quotes_or_comments_are_not_commands(command):
    assert decision(command) in (None, guard.ALLOW)


def test_unparseable_line_about_gitlab_asks_and_others_stay_silent():
    assert decision("glab mr note 45 -m 'unterminated") == guard.ASK
    assert decision("echo 'unterminated") is None


def test_reason_tells_the_session_not_to_generalise_or_work_around():
    reason = guard.decide("glab ci trigger prod_aoa_deploy", CONFIG)[1]
    assert guard.decide("glab ci trigger prod_aoa_deploy", CONFIG)[2] == "production-job"
    assert "only Peter deploys to production" in reason
    assert "other commands are not affected" in reason
    assert "Do not look for another way" in reason


def hook_input(command, tool="Bash"):
    return json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "local-1",
            "tool_name": tool,
            "tool_input": {"command": command},
        }
    )


def test_hook_output_format_and_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    out = json.loads(guard.run(hook_input("glab ci trigger prod_aoa_deploy"), CONFIG))
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["hookSpecificOutput"]["permissionDecisionReason"]
    entry = json.loads((tmp_path / "audit.jsonl").read_text())
    assert (entry["tool"], entry["sid"], entry["result"]) == ("guard", "", "deny: production-job")
    assert entry["summary"] == "local=local-1 glab ci trigger prod_aoa_deploy"


def test_audit_names_the_cc_tap_session_when_it_is_linked_and_masks_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    (tmp_path / "links.json").write_text(json.dumps({"01A": "/p/-w-infra/local-1.jsonl", "01B": "none:1"}))
    token = "glpat-" + "AbCdEf0123456789xyz_"
    guard.run(hook_input(f"GITLAB_TOKEN={token} glab ci trigger prod_aoa_deploy"), CONFIG)
    entry = json.loads((tmp_path / "audit.jsonl").read_text())
    assert entry["sid"] == "session_01A"
    assert token not in entry["summary"]
    assert "prod_aoa_deploy" in entry["summary"]


def test_hook_is_silent_when_it_has_no_decision(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    assert guard.run(hook_input("pytest -q"), CONFIG) == ""
    assert guard.run(hook_input("prod_aoa_deploy", tool="Read"), CONFIG) == ""
    assert guard.run("not json", CONFIG) == ""
    assert not (tmp_path / "audit.jsonl").exists()


def test_configured_job_names_are_used():
    config = {**CONFIG, "guard_production_jobs": ["deploy_live"], "guard_allowed_jobs": ["deploy_test"]}
    assert guard.decide("glab ci trigger deploy_live", config)[0] == guard.DENY
    assert guard.decide("glab ci trigger deploy_test", config)[0] == guard.ALLOW
    assert guard.decide("glab ci trigger prod_aoa_deploy", config)[0] == guard.ASK


def test_printed_settings_carry_the_hook_and_deny_rules():
    out = guard.settings(CONFIG, "/venv/bin/cc_tap_guard")
    assert out["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert out["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/venv/bin/cc_tap_guard"
    assert "Bash(*prod_aoa_deploy*)" in out["permissions"]["deny"]
    assert "ask" not in out["permissions"]


def test_allow_decision_is_returned_and_audited_with_its_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    command = "glab ci trigger qa_aoa_deploy -p 3149169974 -R drfirst/peerson/mcp-web-search"
    out = json.loads(guard.run(hook_input(command), CONFIG))["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    entry = json.loads((tmp_path / "audit.jsonl").read_text())
    assert entry["result"] == "allow: ci-trigger-allowed-job"
    assert command in entry["summary"]


def test_settings_carry_allow_rules_for_deploys_tags_and_the_scratch_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    allow = guard.settings(CONFIG, "/venv/bin/cc_tap_guard")["permissions"]["allow"]
    assert "Bash(glab ci trigger qa_aoa_deploy *)" in allow
    assert "Bash(glab ci trigger stg_aoa_deploy *)" in allow
    assert "Bash(git tag snapshot/*)" in allow
    assert "Bash(git push origin snapshot/*)" in allow
    assert f"Edit(/{tmp_path.resolve()}/scratch/**)" in allow
    assert not any("prod_aoa_deploy" in rule for rule in allow)


def test_line_read_but_left_undecided_still_leaves_an_audit_line(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    command = "cd /w/x && glab api projects/1/pipelines | python3 summarise.py"
    assert guard.run(hook_input(command), CONFIG) == ""
    entry = json.loads((tmp_path / "audit.jsonl").read_text())
    assert entry["result"] == "no decision: api-read beside other commands"
    assert command in entry["summary"]
    # A line with nothing the guard knows about is not logged at all.
    guard.run(hook_input("pytest -q && ls"), CONFIG)
    assert len((tmp_path / "audit.jsonl").read_text().splitlines()) == 1


def prompt_input(prompt, local="local-1"):
    return json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": local, "prompt": prompt})


@pytest.fixture
def closed_session(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    (tmp_path / "links.json").write_text(json.dumps({"01A": "/p/-w-infra/local-1.jsonl"}))
    dropped = [{"message_id": "m2", "text": "[orchestrator] now tag and deploy feed-ui to QA"}]
    closed = {"at": "2026-12-04T08:00:00Z", "reason": "night run finished", "dropped": dropped}
    (tmp_path / "meta.json").write_text(json.dumps({"01A": {"closed": closed}}))
    return tmp_path


def test_dropped_message_is_blocked_when_the_session_is_resumed(closed_session):
    wrapped = "[orchestrator] now tag and deploy\n  feed-ui to QA\n\nThis came from another Claude session."
    out = json.loads(guard.run(prompt_input(wrapped), CONFIG))
    assert out["decision"] == "block"
    assert "night run finished" in out["reason"]
    entry = json.loads((closed_session / "audit.jsonl").read_text())
    assert (entry["tool"], entry["sid"], entry["result"]) == (
        "guard",
        "session_01A",
        "block: dropped-message",
    )


def test_other_prompts_and_other_sessions_pass(closed_session):
    assert guard.run(prompt_input("[orchestrator] a new request after the resume"), CONFIG) == ""
    assert guard.run(prompt_input("please continue"), CONFIG) == ""
    assert (
        guard.run(prompt_input("[orchestrator] now tag and deploy feed-ui to QA", local="local-2"), CONFIG)
        == ""
    )
    assert not (closed_session / "audit.jsonl").exists()


def test_settings_wire_the_prompt_hook():
    hooks = guard.settings(CONFIG, "/venv/bin/cc_tap_guard")["hooks"]
    assert hooks["UserPromptSubmit"][0]["hooks"][0]["command"] == "/venv/bin/cc_tap_guard"
