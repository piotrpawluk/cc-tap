"""Secrets files: usable by `source`, unreadable otherwise, masked in everything passed on."""

import json

import pytest

from cc_tap import control, guard, secrets
from cc_tap.redact import MASK, redact_text


@pytest.fixture
def state(tmp_path, monkeypatch):
    home = tmp_path / ".cc-tap"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "qa-accounts.env").write_text(
        'QA_KEYCLOAK_USER=some.user\nexport QA_KEYCLOAK_PASS="Zx9!long-value"\nQA_PIN=12\n'
    )
    monkeypatch.setenv("CC_TAP_STATE_DIR", str(home))
    return home


def decide(command):
    return guard.decide(command, dict(control.DEFAULT_CONFIG))


def test_values_are_masked_but_user_names_and_short_values_are_not(state):
    text = redact_text("login some.user with Zx9!long-value and 12")
    assert text == f"login some.user with {MASK} and 12"
    assert secrets.names() == ["QA_KEYCLOAK_USER", "QA_KEYCLOAK_PASS", "QA_PIN"]


def test_a_changed_file_is_read_again(state):
    redact_text("x")
    (state / "secrets" / "more.env").write_text("OTHER_TOKEN=another-long-value\n")
    assert MASK in redact_text("another-long-value")


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.cc-tap/secrets/qa-accounts.env",
        "grep PASS $HOME/.cc-tap/secrets/qa-accounts.env",
        "head -1 < ~/.cc-tap/secrets/qa-accounts.env",
        "cp ~/.cc-tap/secrets/qa-accounts.env /tmp/x",
        "bash -c 'cat ~/.cc-tap/secrets/qa-accounts.env'",
        "ls ~/.CC-TAP/secrets",
        "source ~/.cc-tap/secrets/qa-accounts.env; cat ~/.cc-tap/secrets/qa-accounts.env",
        'cat ~/.cc-tap/"secrets"/qa-accounts.env',
    ],
)
def test_reading_a_secrets_file_is_denied(state, command):
    decision, _, rule = decide(command)
    assert (decision, rule) == ("deny", "secrets-file")


@pytest.mark.parametrize(
    "tail",
    [
        "echo $QA_KEYCLOAK_PASS",
        'echo "pass: ${QA_KEYCLOAK_PASS}"',
        "printf %s $qa_keycloak_pass",
        "printenv",
        "env",
        "env | grep QA",
        "set -x; curl https://example.com",
        "export -p",
        "declare -p QA_KEYCLOAK_PASS",
        "bash -xc 'true'",
    ],
)
def test_printing_after_sourcing_is_denied(state, tail):
    decision, _, rule = decide(f"source ~/.cc-tap/secrets/qa-accounts.env && {tail}")
    assert (decision, rule) == ("deny", "secrets-print")


@pytest.mark.parametrize(
    "command",
    [
        'source ~/.cc-tap/secrets/qa-accounts.env && curl -s -d "password=$QA_KEYCLOAK_PASS" https://qa.example.com/login',
        ". ~/.cc-tap/secrets/qa-accounts.env; node login.js",
        "set -euo pipefail; source ~/.cc-tap/secrets/qa-accounts.env; ./login.sh",
        "echo secrets are kept elsewhere",
    ],
)
def test_using_a_secrets_file_is_not_denied(state, command):
    assert decide(command)[0] != "deny"


def test_helper_scripts_run_and_are_read_but_not_changed(state):
    for command in [
        "~/.cc-tap/bin/loki-query qa '{a=\"b\"}' 1h",
        "ls -la ~/.cc-tap/bin",
        "cat ~/.cc-tap/bin/loki-query | head -20",
        "~/.cc-tap/bin/a ~/.cc-tap/bin/b",
    ]:
        assert decide(command)[0] is None, command
    for command in [
        "echo x > ~/.cc-tap/bin/loki-query",
        "cp /tmp/x ~/.cc-tap/bin/loki-query",
        "chmod +x ~/.cc-tap/bin/x && ~/.cc-tap/bin/x",
        "sed -i '' s/a/b/ ~/.cc-tap/bin/loki-query",
    ]:
        decision, _, rule = decide(command)
        assert (decision, rule) == ("deny", "helper-scripts"), command


def test_a_script_written_by_heredoc_may_name_the_secrets_directory(state):
    body = "// start as: source ~/.cc-tap/secrets/qa-accounts.env && node probe.mjs"
    script = f"cd /tmp/x && cat > probe.mjs <<'EOF'\n{body}\nEOF"
    assert decide(script)[0] != "deny"
    piped = "bash <<'EOF'\ncat ~/.cc-tap/secrets/qa-accounts.env\nEOF"
    assert decide(piped)[:1] == ("deny",)
    after = script + "\ncat ~/.cc-tap/secrets/qa-accounts.env"
    assert decide(after)[:1] == ("deny",)


def test_settings_carry_the_rules(state):
    permissions = guard.settings(dict(control.DEFAULT_CONFIG), "cc_tap_guard")["permissions"]
    assert f"Bash({state}/bin/*)" in permissions["allow"]
    assert any(rule.startswith("Read(") and rule.endswith("secrets/**)") for rule in permissions["deny"])
    assert any(rule.startswith("Edit(") and rule.endswith("bin/**)") for rule in permissions["deny"])


def test_signed_in_state_is_used_by_path_only_and_masked(state):
    (state / "run").mkdir()
    cookie = "eyJhbGciOiJSUzI1NiJ9.session-cookie-value"
    (state / "run" / "qa-state.json").write_text(
        json.dumps(
            {
                "cookies": [
                    {"name": "KEYCLOAK_IDENTITY_LEGACY", "value": cookie, "domain": "auth.qa.example.com"},
                    {"name": "f", "value": "1"},
                ],
                "sessionStorage": {"iish.token": "stored-token-0123456789"},
                "origin": "https://peerson.qa.example.com",
            }
        )
    )
    assert redact_text(f"cookie {cookie} flag 1") == f"cookie {MASK} flag 1"
    assert redact_text("stored-token-0123456789") == MASK
    plain = "KEYCLOAK_IDENTITY_LEGACY at auth.qa.example.com and https://peerson.qa.example.com"
    assert redact_text(plain) == plain
    for command in [
        "cat ~/.cc-tap/run/qa-state.json",
        "jq .cookies ~/.cc-tap/run/qa-state.json",
        "cp ~/.cc-tap/run/qa-state.json /tmp/x",
        "node -e 1 < ~/.cc-tap/run/qa-state.json",
    ]:
        decision, _, rule = decide(command)
        assert (decision, rule) == ("deny", "run-state"), command
    for command in [
        "QA_STATE=~/.cc-tap/run/qa-state.json node check.mjs",
        "node check.mjs --state ~/.cc-tap/run/qa-state.json",
        "test -f ~/.cc-tap/run/qa-state.json && echo present",
        "ls -l ~/.cc-tap/run",
    ]:
        assert decide(command)[0] != "deny", command
    denied = guard.settings(dict(control.DEFAULT_CONFIG), "cc_tap_guard")["permissions"]["deny"]
    assert any(rule.startswith("Read(") and rule.endswith("run/**)") for rule in denied)
