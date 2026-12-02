"""Tests for secret masking."""

import pytest

from cc_tap.redact import MASK, redact, redact_text

# Fake tokens are assembled at runtime so that no token-shaped literal sits in the repository.
BODY = "AbCdEf0123456789xyz_"
GLPAT = "glpat-" + BODY


@pytest.mark.parametrize(
    "secret",
    [
        GLPAT,
        "glsa_" + BODY + "AbCd_1a2b3c4d",
        "sk-" + "ant-oat01-" + BODY,
        "AKIA" + "IOSFODNN7EXAMPLE",
        "ghp_" + BODY.replace("_", "") * 2,
        ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0", "dozjgNryP4J3jVmNHl0w5N"]),
    ],
)
def test_known_token_formats_are_masked(secret):
    out = redact_text(f"token is {secret} ok")
    assert secret not in out
    assert MASK in out


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("export GITLAB_TOKEN=abc123def", "abc123def"),
        ('"client_secret": "s3cr3tvalue"', "s3cr3tvalue"),
        ("password: Hunter2!", "Hunter2!"),
        ("hasło: Tajne123", "Tajne123"),
        ("login: qa.user pass: Qa!2026", "Qa!2026"),
        ("curl -H 'Authorization: Bearer abcdefghijklmnop1234'", "abcdefghijklmnop1234"),
        ("https://deploy:Sup3rPass@gitlab.example.com/x.git", "Sup3rPass"),
        ("KC: qa.user@example.com / Passw0rd!", "Passw0rd!"),
        ('{\\"api_key\\": \\"abcd1234efgh\\"}', "abcd1234efgh"),
    ],
)
def test_labelled_secrets_are_masked(text, secret):
    out = redact_text(text)
    assert secret not in out
    assert MASK in out


@pytest.mark.parametrize(
    "text",
    [
        '"input_tokens": 527, "max_tokens": 1000000',
        "bypass: true",
        "the monkey sat on the keyboard",
        "see https://gitlab.example.com/group/project/-/merge_requests/12",
        "Wait for CI on round-2 commit",
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert redact_text(text) == text


def test_structures_are_masked_by_field_name_and_content():
    event = {
        "uuid": "1",
        "usage": {"input_tokens": 5},
        "env": {"API_KEY": "abcd", "DEBUG": "1"},
        "content": [{"type": "text", "text": f"use {GLPAT} here"}],
    }
    out = redact(event)
    assert out["env"] == {"API_KEY": MASK, "DEBUG": "1"}
    assert out["usage"] == {"input_tokens": 5}
    assert out["content"][0]["text"] == f"use {MASK} here"
    assert event["env"]["API_KEY"] == "abcd"


def test_passwords_written_after_a_credentials_hint_are_masked():
    text = (
        "creds (test accounts on QA - no security issues):\n"
        "KC: jsmith / Welcome123\n"
        "iPrescribe: drtest1 / Rx!Test99\n"
        "/Users/p/Downloads/voice1A.mp3\n"
        "I have Chrome running with a tab logged into QA"
    )
    out = redact_text(text)
    assert "Welcome123" not in out
    assert "Rx!Test99" not in out
    assert "jsmith" in out
    assert "/Users/p/Downloads/voice1A.mp3" in out
    assert "I have Chrome running" in out


def test_password_looking_words_without_a_hint_are_left_alone():
    text = "renamed getUser2Name to fetchUserV2 in Base64Url.ts"
    assert redact_text(text) == text


def test_login_slash_password_lines_after_a_creds_heading_are_masked():
    text = (
        "creds (test accounts on QA - no security issues):\n"
        "KC:\n"
        "anna.nowak12 / Zima2026\n"
        "iPrescribe:\n"
        "drtest7 / Zima2026\n"
        "/Users/p/Downloads/note.mp3\n"
        "I have Chrome running with a tab logged into QA - how can I fix the automation extension?"
    )
    out = redact_text(text)
    assert "Zima2026" not in out
    assert out.count(MASK) == 2
    assert "anna.nowak12 / " in out
    assert "drtest7 / " in out
    assert "/Users/p/Downloads/note.mp3" in out


@pytest.mark.parametrize(
    "word",
    [
        "2026-11-16T16:57:31.888988Z",
        "16:57:31",
        "toolu_011Fj1PfqXypKMKbrWRm9pyX",
        "req_011CeSrWnoZt7j8ta2C4mbU4",
        "8180b87d-6e7b-4579-b302-6b5ad7e766eb",
        "2.1.334",
        "PC-1021",
        "9863b05",
    ],
)
def test_identifiers_near_a_credentials_hint_are_not_masked(word):
    text = f"login flow fixed, see <id>{word}</id> and {word} for details"
    assert redact_text(text) == text


def test_issue_keys_are_not_secrets():
    assert redact({"jira_key": "PC-866", "api_key": "abcd1234"}) == {"jira_key": "PC-866", "api_key": MASK}
    assert redact_text('jira_key: PC-866, "jira_key": "PC-866"') == 'jira_key: PC-866, "jira_key": "PC-866"'


def test_deploy_report_keeps_commit_hashes_and_image_tags():
    report = (
        "The fix is deployed to QA, but the chat checks are not done: the app needs a sign-in "
        "and I am not allowed to type the account password there.\n\n"
        "## Live on QA\n\n"
        "- **Commit:** `8001e31` (merge of MR !199 into `main`; the fix itself is `a867130`)\n"
        "- **Git tag:** `snapshot/main_20261202-1/2.2.0`\n"
        "- **Image tag:** `brainstorm-2.2.0-202612021820-8001e310`, replacing "
        "`brainstorm-2.2.0-202611302204-94095022`\n"
        "- QA deploy job: https://gitlab.com/drfirst/peerson/brainstorm/-/jobs/18581953982 (success)\n"
    )
    assert redact_text(report) == report


def test_password_on_the_hint_line_is_still_masked():
    assert "Hunter2x" not in redact_text("the password is Hunter2x for now")
    assert "`Hunter2x`" not in redact_text("password: `Hunter2x`")


def test_bypass_flag_is_not_a_secret():
    assert redact({"bypass": True, "pass": "hunter22"}) == {"bypass": True, "pass": MASK}
