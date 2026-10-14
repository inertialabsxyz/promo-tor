"""Channel connections (architecture §7, §13; FR-7). Frozen. Used by A.4 to A.6.

No response model here has a credential field (EV-9). The one request that carries a credential
holds it as a `SecretStr`, which is masked in reprs, logs and validation errors.
"""

from datetime import datetime
from typing import Annotated, Any

from pydantic import SecretStr, StringConstraints

from promotor.schemas.common import RequestModel, ResponseModel
from promotor.schemas.enums import ConnectionChannel, ConnectionStatus


class EmailConnectionRequest(RequestModel):
    """Body of `PUT /connections/email`: the provider API key and a verified from-address."""

    api_key: SecretStr
    # The organisation's own sending address — not a recipient.
    from_address: Annotated[str, StringConstraints(min_length=3, max_length=320)]


class ConnectionResponse(ResponseModel):
    channel: ConnectionChannel
    status: ConnectionStatus
    account_ref: str | None
    scopes: list[str]
    # Non-secret channel settings, e.g. the email from-address.
    settings: dict[str, Any]
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ConnectionListResponse(ResponseModel):
    connections: list[ConnectionResponse]


class OAuthStartRequest(RequestModel):
    """The optional body of `POST /connections/{channel}/oauth/start` (architecture §13)."""

    # The host's page where the person started. After the consent, the callback sends the
    # browser there with `channel` and `result`. Its origin must be permitted
    # (`oauth_return_origins`); `connections/oauth.py` checks it.
    return_url: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None


class OAuthStartResponse(ResponseModel):
    """Where to send the user to grant access (`POST /connections/{channel}/oauth/start`)."""

    authorization_url: str
    expires_at: datetime
