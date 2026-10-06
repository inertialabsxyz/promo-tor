"""Console settings (architecture §15).

Every field comes from the environment with the prefix `PROMOTOR_CONSOLE_`. The console reads no
setting of the api or the worker, and they read none of these.
"""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SESSION_SECONDS = 7 * 24 * 60 * 60


class ConsoleSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PROMOTOR_CONSOLE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # The address of the api, without `/v1`.
    api_base_url: str = Field(min_length=1)
    # Each secret is a `SecretStr`: its value is masked in a repr and in a validation error.
    api_key: SecretStr = Field(min_length=1)
    # The organisation's inbound webhook secret: the host stand-in forms sign with it (§20.4).
    inbound_webhook_secret: SecretStr = Field(min_length=1)
    # `name:code` pairs with a comma between them. `console/auth.py` reads and checks them. An
    # empty value is kept as it is, so that `auth` gives the error that names the testers.
    testers: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    session_seconds: int = Field(default=DEFAULT_SESSION_SECONDS, gt=0)
