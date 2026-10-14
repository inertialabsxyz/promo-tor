"""Settings (architecture §15). Frozen.

Every field comes from the environment with the prefix `PROMOTOR_`. Fields that later phases use
are declared here so that no later phase edits this file.
"""

from functools import lru_cache
from typing import Annotated, Any, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from promotor.origins import origin
from promotor.schemas.enums import ChannelName, LandingExpiryAction

# The local Compose database (docker-compose.yml). Production always sets PROMOTOR_DATABASE_URL.
_LOCAL_DATABASE_URL = "postgresql+psycopg://promotor:promotor@localhost:5432/promotor"


def _split_commas(value: Any) -> Any:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PROMOTOR_",
        env_file=".env",
        env_file_encoding="utf-8",
        # An empty value (as in .env.example) means "not set".
        env_ignore_empty=True,
        extra="ignore",
    )

    # --- Core ---
    environment: str = "development"
    database_url: str = _LOCAL_DATABASE_URL
    # Direct (unpooled) endpoint, used for migrations; falls back to `database_url`.
    database_url_direct: str | None = None
    # Comma-separated Fernet keys, newest first (MultiFernet, so keys can be rotated).
    credentials_encryption_keys: SecretStr | None = None
    worker_tick_seconds: float = Field(default=30, gt=0)
    # The worker serves its Prometheus metrics on this port. Unset: they are not exposed.
    worker_metrics_port: int | None = Field(default=None, ge=1, le=65535)

    # --- promo-kit ---
    promokit_base_url: str = "http://localhost:8001"
    promokit_api_key: SecretStr | None = None
    promokit_timeout_seconds: float = Field(default=120, gt=0)

    # --- Channels ---
    enabled_channels: Annotated[list[ChannelName], NoDecode] = [
        ChannelName.LANDING,
        ChannelName.EMAIL,
        ChannelName.X,
        ChannelName.INSTAGRAM,
    ]
    email_provider: str = "resend"

    # --- Schedule ---
    mid_cycle_fraction: float = Field(default=0.5, gt=0, lt=1)
    last_call_offset_seconds: int = Field(default=172800, ge=0)
    publish_grace_seconds: int = Field(default=7200, ge=0)
    publishing_timeout_seconds: int = Field(default=300, gt=0)

    # --- Hosting ---
    asset_store_endpoint: str | None = None
    asset_store_bucket: str | None = None
    asset_store_access_key: SecretStr | None = None
    asset_store_secret_key: SecretStr | None = None
    asset_public_base_url: str | None = None
    landing_expiry_days: int = Field(default=30, ge=0)
    landing_expiry_action: LandingExpiryAction = LandingExpiryAction.REPLACE

    # --- X / Instagram ---
    x_client_id: str | None = None
    x_client_secret: SecretStr | None = None
    instagram_app_id: str | None = None
    instagram_app_secret: SecretStr | None = None
    oauth_redirect_base_url: str | None = None
    # The origins of the permitted OAuth return addresses (§13). Empty: none is permitted, and the
    # callback always shows its page.
    oauth_return_origins: Annotated[list[str], NoDecode] = []

    # --- Webhooks ---
    webhook_max_attempts: int = Field(default=8, ge=1)
    webhook_signature_tolerance_seconds: int = Field(default=300, gt=0)

    # --- Agent ---
    agent_enabled: bool = False
    agent_model: str = "claude-opus-5-5"
    anthropic_api_key: SecretStr | None = None
    agent_run_interval_seconds: int = Field(default=86400, gt=0)
    agent_post_review_delay_seconds: int = Field(default=86400, ge=0)
    agent_sales_milestones: Annotated[list[float], NoDecode] = [0.5, 0.75, 0.9]
    agent_max_open_proposals: int = Field(default=3, ge=0)
    agent_max_turns: int = Field(default=12, ge=1)
    agent_token_budget: int = Field(default=200000, ge=1)
    agent_run_timeout_seconds: int = Field(default=300, gt=0)
    # USD per million tokens, used to record each run's cost (NFR-5). Unset: cost is not recorded.
    agent_input_price_per_mtok: float | None = Field(default=None, ge=0)
    agent_output_price_per_mtok: float | None = Field(default=None, ge=0)
    metrics_refresh_seconds: int = Field(default=21600, gt=0)
    metrics_window_days: int = Field(default=14, ge=0)

    @field_validator("enabled_channels", "agent_sales_milestones", mode="before")
    @classmethod
    def _parse_comma_separated(cls, value: Any) -> Any:
        return _split_commas(value)

    @field_validator("oauth_return_origins", mode="before")
    @classmethod
    def _parse_origins(cls, value: Any) -> Any:
        return _split_commas(value)

    @field_validator("oauth_return_origins")
    @classmethod
    def _origins_only(cls, value: list[str]) -> list[str]:
        normal = []
        for entry in value:
            found = origin(entry)
            parts = urlsplit(entry)
            if found is None or parts.path not in ("", "/") or parts.query:
                # The entry is not repeated: the error goes to the log of the process.
                raise ValueError(
                    "oauth_return_origins must be origins such as https://tickets.example, "
                    "with no path"
                )
            normal.append(found)
        return normal

    @field_validator("agent_sales_milestones")
    @classmethod
    def _milestones_are_fractions(cls, value: list[float]) -> list[float]:
        if any(not 0 < milestone <= 1 for milestone in value):
            raise ValueError("agent_sales_milestones must be fractions of capacity in (0, 1]")
        return sorted(value)

    @model_validator(mode="after")
    def _fake_channel_rules(self) -> Self:
        if ChannelName.FAKE in self.enabled_channels:
            if self.is_production:
                raise ValueError("the fake channel cannot be enabled in production")
            if self.enabled_channels != [ChannelName.FAKE]:
                raise ValueError("the fake channel cannot be combined with real channels")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def fake_channels_only(self) -> bool:
        """True when every item is routed to the fake channel (architecture §11)."""
        return self.enabled_channels == [ChannelName.FAKE]

    @property
    def migration_database_url(self) -> str:
        return self.database_url_direct or self.database_url

    def encryption_keys(self) -> list[str]:
        """The Fernet keys in `credentials_encryption_keys`, newest first."""
        if self.credentials_encryption_keys is None:
            return []
        return _split_commas(self.credentials_encryption_keys.get_secret_value())  # type: ignore[no-any-return]  # _split_commas is typed Any for the validator

    def secret_values(self) -> list[str]:
        """Every configured secret value, for log redaction (architecture §13, EV-9)."""
        values = [
            getattr(self, name).get_secret_value()
            for name, field in type(self).model_fields.items()
            if field.annotation in (SecretStr, SecretStr | None) and getattr(self, name) is not None
        ]
        return [value for value in [*values, *self.encryption_keys()] if value]


@lru_cache
def get_settings() -> Settings:
    return Settings()
