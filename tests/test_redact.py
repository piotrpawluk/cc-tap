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
