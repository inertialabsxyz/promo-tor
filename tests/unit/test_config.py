"""Settings (architecture §15)."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from promotor.config import Settings
from promotor.schemas.enums import ChannelName, LandingExpiryAction


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_defaults_match_the_architecture(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("PROMOTOR_"):
            monkeypatch.delenv(name)
    settings = _settings()
    assert settings.environment == "development"
    assert settings.worker_tick_seconds == 30
    assert settings.worker_metrics_port is None
    assert settings.promokit_timeout_seconds == 120
    assert settings.enabled_channels == ["landing", "email", "x", "instagram"]
    assert settings.email_provider == "resend"
    assert settings.mid_cycle_fraction == 0.5
    assert settings.last_call_offset_seconds == 172800
    assert settings.publish_grace_seconds == 7200
    assert settings.publishing_timeout_seconds == 300
    assert settings.landing_expiry_days == 30
    assert settings.landing_expiry_action == LandingExpiryAction.REPLACE
    assert settings.webhook_max_attempts == 8
    assert settings.webhook_signature_tolerance_seconds == 300
    assert settings.agent_enabled is False
    assert settings.agent_model == "claude-opus-5-5"
    assert settings.agent_run_interval_seconds == 86400
    assert settings.agent_post_review_delay_seconds == 86400
    assert settings.agent_sales_milestones == [0.5, 0.75, 0.9]
    assert settings.agent_max_open_proposals == 3
    assert settings.agent_max_turns == 12
    assert settings.agent_token_budget == 200000
    assert settings.agent_run_timeout_seconds == 300
    assert settings.metrics_refresh_seconds == 21600
    assert settings.metrics_window_days == 14


def test_every_architecture_setting_is_a_field() -> None:
    expected = {
        "environment", "database_url", "database_url_direct", "credentials_encryption_keys",
        "worker_tick_seconds", "worker_metrics_port", "promokit_base_url", "promokit_api_key",
        "promokit_timeout_seconds", "enabled_channels", "email_provider", "mid_cycle_fraction",
        "last_call_offset_seconds", "publish_grace_seconds", "publishing_timeout_seconds",
        "asset_store_endpoint", "asset_store_bucket", "asset_store_access_key",
        "asset_store_secret_key", "asset_public_base_url", "landing_expiry_days",
        "landing_expiry_action", "x_client_id", "x_client_secret", "instagram_app_id",
        "instagram_app_secret", "oauth_redirect_base_url", "oauth_return_origins",
        "webhook_max_attempts",
        "webhook_signature_tolerance_seconds", "agent_enabled", "agent_model",
        "anthropic_api_key", "agent_run_interval_seconds", "agent_post_review_delay_seconds",
        "agent_sales_milestones", "agent_max_open_proposals", "agent_max_turns",
        "agent_token_budget", "agent_run_timeout_seconds", "agent_input_price_per_mtok",
        "agent_output_price_per_mtok", "metrics_refresh_seconds", "metrics_window_days",
    }  # fmt: skip
    assert set(Settings.model_fields) == expected


def test_env_example_lists_every_setting_with_no_value() -> None:
    lines = Path(__file__).parents[2].joinpath(".env.example").read_text().splitlines()
    names = set()
    for line in lines:
        entry = line.removeprefix("# ").strip()
        # The console's variables are fields of `ConsoleSettings`, not of `Settings`;
        # `test_console_settings.py` checks them.
        if entry.startswith("PROMOTOR_CONSOLE_"):
            continue
        if entry.startswith("PROMOTOR_") and "=" in entry:
            name, value = entry.split("=", 1)
            names.add(name.removeprefix("PROMOTOR_").lower())
            if not line.startswith("#"):
                assert value == "", f"{name} has a value in .env.example"
    assert names == set(Settings.model_fields)


def test_values_come_from_prefixed_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMOTOR_ENABLED_CHANNELS", "landing, x")
    monkeypatch.setenv("PROMOTOR_AGENT_SALES_MILESTONES", "0.9,0.25")
    monkeypatch.setenv("PROMOTOR_WORKER_TICK_SECONDS", "5")
    monkeypatch.setenv("PROMOTOR_AGENT_INPUT_PRICE_PER_MTOK", "")
    settings = _settings()
    assert settings.enabled_channels == [ChannelName.LANDING, ChannelName.X]
    assert settings.agent_sales_milestones == [0.25, 0.9]
    assert settings.worker_tick_seconds == 5
    # An empty value, as in .env.example, means "not set".
    assert settings.agent_input_price_per_mtok is None


def test_worker_metrics_port_must_be_a_real_port() -> None:
    assert _settings(worker_metrics_port=9100).worker_metrics_port == 9100
    for bad in (0, 65536):
        with pytest.raises(ValidationError):
            _settings(worker_metrics_port=bad)


def test_unknown_channel_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _settings(enabled_channels="landing,facebook")


def test_fake_channel_is_never_selectable_in_production() -> None:
    assert _settings(enabled_channels="fake").fake_channels_only is True
    with pytest.raises(ValidationError, match="production"):
        _settings(environment="production", enabled_channels="fake")
    with pytest.raises(ValidationError, match="combined"):
        _settings(enabled_channels="fake,landing")


def test_migrations_use_the_direct_url_when_set() -> None:
    assert _settings(database_url="postgresql+psycopg://a/b").migration_database_url == (
        "postgresql+psycopg://a/b"
    )
    direct = _settings(database_url="postgresql+psycopg://a/b", database_url_direct="x://direct")
    assert direct.migration_database_url == "x://direct"


def test_secrets_are_masked_in_the_repr_and_listed_for_redaction() -> None:
    settings = _settings(
        promokit_api_key="pk-very-secret",
        anthropic_api_key="sk-ant-very-secret",
        credentials_encryption_keys="key-one,key-two",
    )
    assert "pk-very-secret" not in repr(settings)
    assert "sk-ant-very-secret" not in repr(settings)
    assert settings.encryption_keys() == ["key-one", "key-two"]
    assert {"pk-very-secret", "sk-ant-very-secret", "key-one", "key-two"} <= set(
        settings.secret_values()
    )
