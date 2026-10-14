"""`ConsoleSettings` (architecture §15)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from promotor.console.settings import ConsoleSettings

ENVIRONMENT = {
    "PROMOTOR_CONSOLE_API_BASE_URL": "http://localhost:8000",
    "PROMOTOR_CONSOLE_API_KEY": "ptk_console-key-0123456789",
    "PROMOTOR_CONSOLE_INBOUND_WEBHOOK_SECRET": "whsec_console-0123456789",
    "PROMOTOR_CONSOLE_TESTERS": "ana:ana-access-code-0123456789",
    "PROMOTOR_CONSOLE_SESSION_SECRET": "console-session-secret-0123456789abcdef",
}


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    # No `.env` file of the developer is read.
    monkeypatch.chdir(tmp_path)
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_the_fields_are_those_of_the_architecture() -> None:
    assert set(ConsoleSettings.model_fields) == {
        "api_base_url",
        "api_key",
        "inbound_webhook_secret",
        "testers",
        "session_secret",
        "session_seconds",
        "organisation_name",
        "public_base_url",
    }


def test_every_field_comes_from_the_environment_with_the_console_prefix(
    environment: pytest.MonkeyPatch,
) -> None:
    settings = ConsoleSettings()
    assert settings.api_base_url == "http://localhost:8000"
    assert settings.api_key.get_secret_value() == "ptk_console-key-0123456789"
    assert settings.inbound_webhook_secret.get_secret_value() == "whsec_console-0123456789"
    assert settings.testers.get_secret_value() == "ana:ana-access-code-0123456789"
    assert settings.session_secret.get_secret_value().startswith("console-session-secret")
    # Seven days (architecture §19 item 52).
    assert settings.session_seconds == 7 * 24 * 60 * 60
    environment.setenv("PROMOTOR_CONSOLE_SESSION_SECONDS", "3600")
    assert ConsoleSettings().session_seconds == 3600
    # The name of the organisation is optional: without it the shell shows no venue field.
    assert settings.organisation_name == ""
    environment.setenv("PROMOTOR_CONSOLE_ORGANISATION_NAME", "Efímera")
    assert ConsoleSettings().organisation_name == "Efímera"


def test_the_console_reads_no_setting_of_the_api(environment: pytest.MonkeyPatch) -> None:
    for name in ("API_KEY", "API_BASE_URL", "INBOUND_WEBHOOK_SECRET"):
        environment.delenv(f"PROMOTOR_CONSOLE_{name}")
        # The same name with the prefix of the api and the worker is not read.
        environment.setenv(f"PROMOTOR_{name}", "a-value-for-the-api")
    environment.setenv("PROMOTOR_DATABASE_URL", "postgresql://user:password@db/promotor")
    with pytest.raises(ValidationError) as raised:
        ConsoleSettings()
    missing = {error["loc"][0] for error in raised.value.errors()}
    assert missing == {"api_key", "api_base_url", "inbound_webhook_secret"}
    assert not hasattr(ConsoleSettings, "database_url")


@pytest.mark.parametrize("name", ["API_BASE_URL", "API_KEY", "INBOUND_WEBHOOK_SECRET"])
def test_a_required_value_that_is_empty_is_an_error_that_names_it(
    environment: pytest.MonkeyPatch, name: str
) -> None:
    environment.setenv(f"PROMOTOR_CONSOLE_{name}", "")
    with pytest.raises(ValidationError) as raised:
        ConsoleSettings()
    assert name.lower() in str(raised.value)


def test_the_login_values_can_be_empty_here_because_auth_refuses_them(
    environment: pytest.MonkeyPatch,
) -> None:
    environment.setenv("PROMOTOR_CONSOLE_TESTERS", "")
    environment.delenv("PROMOTOR_CONSOLE_SESSION_SECRET")
    settings = ConsoleSettings()
    assert settings.testers.get_secret_value() == ""
    assert settings.session_secret.get_secret_value() == ""


def test_no_secret_is_in_a_repr_or_in_a_validation_error(
    environment: pytest.MonkeyPatch,
) -> None:
    settings = ConsoleSettings()
    shown = f"{settings!r} {settings} {settings.model_dump()}"
    for name in ("API_KEY", "INBOUND_WEBHOOK_SECRET", "TESTERS", "SESSION_SECRET"):
        assert ENVIRONMENT[f"PROMOTOR_CONSOLE_{name}"] not in shown
    environment.setenv("PROMOTOR_CONSOLE_SESSION_SECONDS", "0")
    with pytest.raises(ValidationError) as raised:
        ConsoleSettings()
    for value in ENVIRONMENT.values():
        assert value not in str(raised.value) or value == "http://localhost:8000"


def test_the_example_file_has_each_console_variable_with_no_value() -> None:
    example = (Path(__file__).parent.parent.parent / ".env.example").read_text()
    for field in ConsoleSettings.model_fields:
        name = f"PROMOTOR_CONSOLE_{field.upper()}="
        lines = [line for line in example.splitlines() if line.lstrip("# ").startswith(name)]
        assert len(lines) == 1, name
        # A commented-out line shows a default; every other line has no value.
        assert lines[0].startswith("# ") or lines[0] == name, lines[0]


@pytest.mark.parametrize("absent", ["API_BASE_URL", "API_KEY", "INBOUND_WEBHOOK_SECRET"])
def test_no_part_of_a_secret_is_in_the_error_for_an_absent_value(
    environment: pytest.MonkeyPatch, absent: str
) -> None:
    # The start-up error goes to the log of the process. Without `hide_input_in_errors`,
    # pydantic shows there the start and the end of all the values that it read (EV-9).
    environment.delenv(f"PROMOTOR_CONSOLE_{absent}")
    with pytest.raises(ValidationError) as raised:
        ConsoleSettings()
    shown = f"{raised.value} {raised.value!r}"
    assert absent.lower() in shown
    assert "input_value" not in shown
    for name in ("API_KEY", "INBOUND_WEBHOOK_SECRET", "TESTERS", "SESSION_SECRET"):
        value = ENVIRONMENT[f"PROMOTOR_CONSOLE_{name}"]
        assert value[:8] not in shown and value[-8:] not in shown, name
