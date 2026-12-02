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
        "glab ci trigger qa_aoa_deploy",
        "glab ci trigger stg_aoa_deploy -b main",
        "cd ../brainstorm && glab ci trigger -b feature/PC-866 qa_aoa_deploy",
        "glab ci status",
        "glab ci view",
        "glab mr create --fill",
        "glab mr view 12",
        "glab api projects/1/pipelines",
        "curl -s https://gitlab.example.com/api/v4/projects/1/pipelines",
        "git push origin feature/PC-866",
        "curl -X POST https://example.com/hook -d x=1",
        "ls -la && pytest -q",
        "echo stg_aoa_deploy",
    ],
)
def test_ordinary_work_qa_and_staging_pass_without_a_decision(command):
    assert decision(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "glab ci trigger 123456",
        "glab ci trigger",
        "glab ci retry 123456",
        "glab ci trigger -b main",
        "glab ci trigger some_other_job",
        "glab api -X POST projects/1/pipeline -f ref=main",
        "curl --request POST https://gitlab.example.com/api/v4/projects/1/pipeline",
        "glab api projects/1/variables -f key=X -f value=y",
    ],
)
def test_ambiguous_triggers_and_api_writes_ask_the_user(command):
    assert decision(command) == guard.ASK


def test_reason_tells_the_session_not_to_generalise_or_work_around():
    reason = guard.decide("glab ci trigger prod_aoa_deploy", CONFIG)[1]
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
    assert (entry["tool"], entry["sid"], entry["result"]) == ("guard", "", "deny")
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
    assert guard.decide("glab ci trigger deploy_test", config)[0] is None
    assert guard.decide("glab ci trigger prod_aoa_deploy", config)[0] == guard.ASK


def test_printed_settings_carry_the_hook_and_deny_rules():
    out = guard.settings(CONFIG, "/venv/bin/cc_tap_guard")
    assert out["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert out["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/venv/bin/cc_tap_guard"
    assert "Bash(*prod_aoa_deploy*)" in out["permissions"]["deny"]
    assert "ask" not in out["permissions"]
