"""Tests for the generated worker set-up."""

import json

import pytest

from cc_tap import control, worker


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(tmp_path))
    return tmp_path


def test_build_writes_settings_plugin_style_and_mcp(state):
    changed = worker.build(control.DEFAULT_CONFIG)
    root = state / "worker"
    assert "settings.json" in changed and "mcp.json" in changed
    settings = json.loads((root / "settings.json").read_text())
    assert settings["outputStyle"] == "cc-tap-worker:worker"
    assert settings["autoMemoryEnabled"] is False
    assert settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "haiku"
    assert settings["hooks"]["PreToolUse"]  # the guard is still there
    assert json.loads((root / "plugin/.claude-plugin/plugin.json").read_text())["name"] == "cc-tap-worker"
    style = (root / "plugin/output-styles/worker.md").read_text()
    assert style.startswith("---\nname: worker\n")
    assert "R: STATE | key=value" in style
    assert "Never deploy to production" in style  # the standing rules ride along
    assert json.loads((root / "mcp.json").read_text()) == {"mcpServers": {}}


def test_rules_are_the_users_and_are_not_overwritten(state):
    worker.build(control.DEFAULT_CONFIG)
    (state / "rules.md").write_text("- Staging stays on 2.2.\n")
    changed = worker.ensure(control.DEFAULT_CONFIG)
    assert changed == ["plugin/output-styles/worker.md"]
    assert "Staging stays on 2.2." in (state / "worker/plugin/output-styles/worker.md").read_text()
    assert (state / "rules.md").read_text() == "- Staging stays on 2.2.\n"


def test_macros_become_skills_and_removed_ones_go(state):
    macros = state / "macros"
    (macros / "qa").mkdir(parents=True)
    (macros / "qa" / "SKILL.md").write_text("---\nname: qa\ndescription: QA\n---\nDeploy to QA.\n")
    (macros / "status.md").write_text("# Status sweep\nRead only.\n")
    (macros / "_missing.md").write_text("notes, not a macro")
    worker.build(control.DEFAULT_CONFIG)
    skills = state / "worker/plugin/skills"
    assert (skills / "qa/SKILL.md").read_text().endswith("Deploy to QA.\n")
    assert (
        (skills / "status/SKILL.md")
        .read_text()
        .startswith("---\nname: status\ndescription: Status sweep\n---\n")
    )
    assert not (skills / "_missing").exists()
    (macros / "status.md").unlink()
    assert "plugin/skills/status/ (removed)" in worker.ensure(control.DEFAULT_CONFIG)
    assert not (skills / "status").exists()


def test_ensure_does_nothing_when_nothing_changed(state):
    worker.build(control.DEFAULT_CONFIG)
    assert worker.ensure(control.DEFAULT_CONFIG) == []
    assert worker.ensure({**control.DEFAULT_CONFIG, "subagent_model": "sonnet"}) == ["settings.json"]


def test_mcp_file_is_the_users_once_written(state):
    worker.build(control.DEFAULT_CONFIG)
    mine = json.dumps({"mcpServers": {"jira": {"command": "x"}}})
    (state / "worker/mcp.json").write_text(mine)
    worker.build(control.DEFAULT_CONFIG)
    assert (state / "worker/mcp.json").read_text() == mine


def test_settings_carry_memory_excludes_and_the_compact_window(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/x")
    config = {
        **control.DEFAULT_CONFIG,
        "worker_memory_excludes": ["~/.claude/CLAUDE.md", "**/.claude/rules/learning.md"],
        "worker_compact_window": 200000,
    }
    out = worker.settings(config, "cc_tap_guard")
    assert out["claudeMdExcludes"] == ["/Users/x/.claude/CLAUDE.md", "**/.claude/rules/learning.md"]
    assert out["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    plain = worker.settings({**control.DEFAULT_CONFIG, "worker_compact_window": 0}, "cc_tap_guard")
    assert "claudeMdExcludes" not in plain and "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in plain["env"]
    assert (
        worker.settings(dict(control.DEFAULT_CONFIG), "x")["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]
        == "200000"
    )
