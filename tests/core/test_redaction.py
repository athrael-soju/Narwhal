"""Tests for the redaction of credentials from text and structured values."""

from __future__ import annotations

import pytest

from narwhal.redaction import REDACTED, Redactor, credential_field, redact_secrets


@pytest.fixture
def redactor(monkeypatch):
    """Redactor with one long and one short credential in the environment."""
    monkeypatch.setenv("NARWHAL_TEST_TOKEN", "s3cr3t-value")
    monkeypatch.setenv("NARWHAL_TEST_KEY", "ab")
    return Redactor()


@pytest.mark.parametrize(
    ("name", "expected"),
    [("engine_key", True), ("engineKey", True), ("api-key", True), ("max_tokens", False)],
)
def test_credential_field_recognises_snake_kebab_and_camel_case_names(name, expected):
    assert credential_field(name) is expected


TEXT = {
    "env-value": ("got s3cr3t-value back", f"got {REDACTED} back"),
    "short-env-value-whole-word": ("ab cab ab-c", f"{REDACTED} cab ab-c"),
    "url-credentials": ("http://user:pw@host:8000/v1", f"http://{REDACTED}@host:8000/v1"),
    "bearer": ("Authorization: Bearer abc.def", f"Authorization: Bearer {REDACTED}"),
    "basic-after-label": ("authorization: basic Zm9v", f"authorization: basic {REDACTED}"),
    "capitalised-basic": ("Basic Zm9v but basic prose", f"Basic {REDACTED} but basic prose"),
    "query-parameter": ("GET /models?token=zz", f"GET /models?token={REDACTED}"),
    "assigned-env-style": ("PGPASSWORD=hunter2 psql", f"PGPASSWORD={REDACTED} psql"),
    "assigned-camel-case": ("accessToken=xyz", f"accessToken={REDACTED}"),
    "assigned-option": ("--api-key=foo", f"--api-key={REDACTED}"),
    "assigned-quoted": ('call(api_key="abc"),', f'call(api_key="{REDACTED}"),'),
    "ratio-and-plural": ("chars_per_token=3.8 max_tokens=5", "chars_per_token=3.8 max_tokens=5"),
}


@pytest.mark.parametrize(("text", "expected"), TEXT.values(), ids=TEXT)
def test_text_redacts_each_documented_credential_form(redactor, text, expected):
    assert redactor.text(text) == expected


def test_value_redacts_credential_fields_and_option_arguments_through_nesting(redactor):
    document = {
        "engine_key": "k",
        "engineKey": 5,
        "nested": [{"password": "p", "note": "token=abc"}],
        "argv": ["--api-key", "v", "--model", "m"],
    }

    assert redactor.value(document) == {
        "engine_key": REDACTED,
        "engineKey": REDACTED,
        "nested": [{"password": REDACTED, "note": f"token={REDACTED}"}],
        "argv": ["--api-key", REDACTED, "--model", "m"],
    }


@pytest.mark.parametrize("value", [None, True, 3.8], ids=["null", "boolean", "fraction"])
def test_value_keeps_a_credential_field_that_holds_no_credential(redactor, value):
    assert redactor.value({"api_key": value}) == {"api_key": value}


def test_references_collects_credential_fields_and_the_variables_credential_env_fields_name(
    redactor, monkeypatch
):
    monkeypatch.setenv("ENGINE_SECRET_SOURCE", "from-env")
    monkeypatch.setenv("MODEL_SOURCE", "llama")

    redactor.references(
        {
            "api_key_env": "ENGINE_SECRET_SOURCE",
            "model_env": "MODEL_SOURCE",
            "db": [{"password": "pw1"}],
        }
    )

    assert redactor.text("from-env pw1 llama") == f"{REDACTED} {REDACTED} llama"


def test_redact_secrets_redacts_the_extra_values_given():
    assert redact_secrets("user pw2 logged in", ["pw2", ""]) == f"user {REDACTED} logged in"
