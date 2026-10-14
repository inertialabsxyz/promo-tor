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
        # A validation error shows no value. Without this, the error for an absent variable
        # shows the start and the end of all the values that were read, the secrets included,
        # and the start-up error goes to the log of the process (EV-9).
        hide_input_in_errors=True,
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
    # The name of the organisation, for the venue field of the shell. Not a secret. The api has
    # no call that gives it, so it is a setting. Empty: the shell shows no venue field.
    organisation_name: str = Field(default="", max_length=80)
    # The public address of the console, without a path. After the consent of X or Instagram,
    # the api sends the browser back to its connections page (architecture §13, §20.3). Empty:
    # the address of the request. Not a secret.
    public_base_url: str = Field(default="", max_length=200, pattern=r"^(https?://[^/?#\s]+/?)?$")
