"""Shared OAuth helpers and token refresh (architecture §13; FR-7).

Owner: Phase A.5 (the Instagram provider: Phase A.6).

The round trip, the state and the refresh loop know nothing about a platform: each platform is
an `OAuthProvider` in `PROVIDERS`: X and Instagram.

X's OAuth 2.0, as documented at docs.x.com/fundamentals/authentication/oauth-2-0 on 2026-10-03:

- The user grants access at `https://x.com/i/oauth2/authorize` (`response_type=code`, PKCE with
  `code_challenge_method=S256`, `state` up to 500 characters).
- `POST https://api.x.com/2/oauth2/token`, form-encoded, exchanges the code
  (`grant_type=authorization_code`, with `redirect_uri` and `code_verifier`) and refreshes a
  token (`grant_type=refresh_token`). A confidential client sends its ID and secret as HTTP
  Basic; a public client sends `client_id` in the form. The code is valid for 30 seconds.
- An access token is valid for two hours. The `offline.access` scope adds a refresh token.
  (Not on that page: a refresh answers with a new refresh token, and the old one stops working.)
- `GET https://api.x.com/2/users/me` names the account (`tweet.read`, `users.read`).

Instagram Login for Business and Creator accounts ("Instagram API with Instagram Login"), as
documented at developers.facebook.com/docs/instagram-platform on 2026-10-03:

- The user grants access at `https://www.instagram.com/oauth/authorize` (`response_type=code`,
  `client_id`, `redirect_uri`, `scope`, `state`). There is no PKCE.
- `POST https://api.instagram.com/oauth/access_token`, form-encoded, exchanges the code for a
  short-lived token (one hour): `client_id`, `client_secret`, `grant_type=authorization_code`,
  `redirect_uri`, `code`. It answers with `access_token`, `user_id` and `permissions`.
- `GET https://graph.instagram.com/access_token` (`grant_type=ig_exchange_token`,
  `client_secret`, `access_token`) exchanges that for a long-lived token, valid for 60 days.
- `GET https://graph.instagram.com/refresh_access_token` (`grant_type=ig_refresh_token`,
  `access_token`) gives a new 60-day token. The token must be at least 24 hours old and not
  expired. There is no refresh token: the long-lived token refreshes itself.
- `GET https://graph.instagram.com/<version>/me?fields=user_id,username,account_type` names the
  account. `user_id` is the Instagram professional account ID that the publishing calls use.
- `account_type`, as documented at
  developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/get-started
  on 2026-10-09 (API v25.0): "Can be `Business` or `Media_Creator`". The page shows no example
  answer with the field, and the documentation of the older Basic Display API wrote the same
  values in capitals (`BUSINESS`, `MEDIA_CREATOR`, `PERSONAL`). The letter case of the answer
  is thus not sure: the value is compared with no regard to letter case and to white space at
  its ends, and is stored in lower case. `Creator` is not a documented value and is not
  accepted: a Creator account is `Media_Creator`.

No token, client secret, authorisation code or PKCE verifier is ever logged, returned or put in
an error message (EV-9).

After the consent, the browser goes back to the host's return address with the result, or sees a
short page (`callback`; inertialabsxyz/promo-tor#61). Only a return address on a permitted origin
is stored, so the callback is not an open redirect, and the address it sends the browser to holds
no token, code or state.
"""

import asyncio
import base64
import hashlib
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import __version__
from promotor.api.errors import ApiError, Conflict, UpstreamUnavailable, ValidationFailed
from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR, Actor
from promotor.channels.base import PermanentError, TransientError
from promotor.connections import crypto, service
from promotor.db.models import Connection, OAuthState
from promotor.db.session import session_scope
from promotor.observability import TOKEN_REFRESH_FAILURES, register_secret
from promotor.origins import origin
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    ConnectionChannel,
    ConnectionStatus,
    FailureCode,
    OAuthChannel,
    OAuthResult,
)

log = structlog.get_logger(__name__)

# How long the user has to grant access before the state stops working.
STATE_TTL_SECONDS = 600
# `refresh_due` refreshes a token this long before it expires: many worker ticks.
REFRESH_MARGIN_SECONDS = 900
# An adapter about to use a token refreshes it first if it has less than this left.
USE_MARGIN_SECONDS = 60
# After a refresh that failed and can be tried again: the wait before the next try, doubled for
# each failure in a row, up to the maximum.
REFRESH_RETRY_BASE_SECONDS = 60
REFRESH_RETRY_MAX_SECONDS = 3600
REQUEST_TIMEOUT_SECONDS = 30.0
# The longest `state` and `code` that the callback reads. A longer one is not a value that
# promo-tor or the platform gave.
MAX_STATE_LENGTH = 500
MAX_CODE_LENGTH = 2000
# The `error` of the platform's redirect when the person did not give access (RFC 6749 §4.1.2.1).
CONSENT_DENIED_ERROR = "access_denied"
USER_AGENT = f"promo-tor/{__version__}"

X_AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
X_TOKEN_URL = "https://api.x.com/2/oauth2/token"
X_ME_URL = "https://api.x.com/2/users/me"
# Least privilege (NFR-3): publish a post (`tweet.write`), read the account's own posts and
# their public metrics (`tweet.read`, `users.read`; FR-15), and refresh (`offline.access`).
X_SCOPES = ("tweet.read", "tweet.write", "users.read", "offline.access")

INSTAGRAM_AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
INSTAGRAM_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
INSTAGRAM_GRAPH_URL = "https://graph.instagram.com"
INSTAGRAM_API_VERSION = "v25.0"
# Least privilege (NFR-3): read the account and its media (`instagram_business_basic`), publish
# a post (`instagram_business_content_publish`) and read aggregate post insights
# (`instagram_business_manage_insights`; FR-15). Not messages, not comments.
INSTAGRAM_SCOPES = (
    "instagram_business_basic",
    "instagram_business_content_publish",
    "instagram_business_manage_insights",
)
# The account types the API can publish to, in the normal form of `_account_type`. A personal
# account, an unknown type and an answer with no type are refused.
INSTAGRAM_PROFESSIONAL_ACCOUNT_TYPES = frozenset({"business", "media_creator"})
# The longest account type that is repeated in a log or a refusal.
_ACCOUNT_TYPE_SHOWN_LENGTH = 64
# Graph API error codes: the access token is not accepted (190, 102); a passing fault or a rate
# limit (1, 2, 4, 17, 32, 341, 613).
_GRAPH_TOKEN_REJECTED = frozenset({102, 190})
_GRAPH_PASSING = frozenset({1, 2, 4, 17, 32, 341, 613})
# OAuth errors that refuse the client, not the grant (RFC 6749 §5.2). X answers a wrong client
# secret, or none, with `401 unauthorized_client`.
_CLIENT_REFUSALS = frozenset({"invalid_client", "unauthorized_client"})


@dataclass(frozen=True)
class TokenSet:
    """What a platform's token endpoint gave: the credentials to store, and when they expire."""

    credentials: dict[str, Any]
    scopes: list[str]
    expires_at: datetime | None


@dataclass(frozen=True)
class Account:
    """The connected account: its reference for staff, and the non-secret settings to store."""

    ref: str
    settings: dict[str, Any]


class GrantRejected(Exception):
    """The platform refused the code or the token: only connecting again fixes it."""


class ClientRejected(Exception):
    """The platform refused promo-tor's own client (its ID or secret), not the grant: the
    deployment's settings are wrong, and the tokens can still be good."""


class ProviderUnavailable(Exception):
    """The platform did not answer, or answered with a passing error."""


class OAuthProvider(Protocol):
    channel: OAuthChannel

    def is_configured(self, rt: Runtime) -> bool:
        """Whether the settings this platform needs are present."""
        ...

    def authorization_url(
        self, rt: Runtime, *, state: str, redirect_uri: str, verifier: str
    ) -> str: ...

    async def exchange(
        self, rt: Runtime, *, code: str, redirect_uri: str, verifier: str
    ) -> TokenSet: ...

    async def refresh(self, rt: Runtime, credentials: Mapping[str, Any]) -> TokenSet: ...

    async def account(self, rt: Runtime, tokens: TokenSet) -> Account: ...


# --- X -----------------------------------------------------------------------------------------


class XProvider:
    channel = OAuthChannel.X

    def is_configured(self, rt: Runtime) -> bool:
        return bool(rt.settings.x_client_id)

    def authorization_url(
        self, rt: Runtime, *, state: str, redirect_uri: str, verifier: str
    ) -> str:
        query = {
            "response_type": "code",
            "client_id": rt.settings.x_client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(X_SCOPES),
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{X_AUTHORIZE_URL}?{urlencode(query)}"

    async def exchange(
        self, rt: Runtime, *, code: str, redirect_uri: str, verifier: str
    ) -> TokenSet:
        return await self._token(
            rt,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )

    async def refresh(self, rt: Runtime, credentials: Mapping[str, Any]) -> TokenSet:
        refresh_token = credentials.get("refresh_token")
        if not refresh_token:
            raise GrantRejected("the connection has no refresh token")
        tokens = await self._token(
            rt, {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
        # X answers with a new refresh token. Should it ever not, the one in use is kept.
        tokens.credentials.setdefault("refresh_token", refresh_token)
        return tokens

    async def account(self, rt: Runtime, tokens: TokenSet) -> Account:
        response = await _send(
            rt,
            "GET",
            X_ME_URL,
            headers={"Authorization": f"Bearer {tokens.credentials['access_token']}"},
        )
        data = _json(response).get("data")
        if not response.is_success or not isinstance(data, dict):
            raise _refusal(response)
        user_id, username = data.get("id"), data.get("username")
        if not isinstance(user_id, str) or not isinstance(username, str):
            raise ProviderUnavailable("x did not name the account")
        return Account(ref=f"@{username}", settings={"user_id": user_id, "username": username})

    async def _token(self, rt: Runtime, form: dict[str, str]) -> TokenSet:
        client_id, client_secret = rt.settings.x_client_id or "", rt.settings.x_client_secret
        auth = None
        if client_secret is not None:
            auth = httpx.BasicAuth(client_id, client_secret.get_secret_value())
        else:
            form = {**form, "client_id": client_id}
        response = await _send(rt, "POST", X_TOKEN_URL, data=form, auth=auth)
        body = _json(response)
        # Before anything can log them: the tokens are masked from here on (EV-9).
        for name in ("access_token", "refresh_token"):
            if isinstance(body.get(name), str):
                register_secret(body[name])
        access_token = body.get("access_token")
        if not response.is_success:
            raise _refusal(response)
        if not isinstance(access_token, str) or not access_token:
            raise ProviderUnavailable("x answered without an access token")
        credentials = {"access_token": access_token}
        if isinstance(body.get("refresh_token"), str) and body["refresh_token"]:
            credentials["refresh_token"] = body["refresh_token"]
        expires_in, scope = body.get("expires_in"), body.get("scope")
        return TokenSet(
            credentials=credentials,
            scopes=scope.split() if isinstance(scope, str) else [],
            expires_at=(
                rt.clock.now() + timedelta(seconds=expires_in)
                if isinstance(expires_in, int) and not isinstance(expires_in, bool)
                else None
            ),
        )


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge of a PKCE verifier (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def _send(rt: Runtime, method: str, url: str, **kwargs: Any) -> httpx.Response:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    try:
        return await rt.http.request(
            method, url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs
        )
    except httpx.HTTPError as exc:
        # The exception's text can quote the request: only its type is kept.
        raise ProviderUnavailable(f"no answer ({type(exc).__name__})") from None


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _refusal(response: httpx.Response) -> Exception:
    """Why a platform call failed. Only the status and the platform's short error name are
    kept: a description could repeat what was sent."""
    body = _json(response)
    name = body.get("error") if isinstance(body.get("error"), str) else body.get("title")
    answer = f"{response.status_code} {name}" if isinstance(name, str) else response.status_code
    if response.status_code == 429 or response.status_code >= 500:
        return ProviderUnavailable(f"answered {answer}")
    if response.status_code == 401 or name in _CLIENT_REFUSALS:
        return ClientRejected(f"answered {answer}")
    return GrantRejected(f"answered {answer}")


# --- Instagram ---------------------------------------------------------------------------------


class InstagramProvider:
    channel = OAuthChannel.INSTAGRAM

    def is_configured(self, rt: Runtime) -> bool:
        return bool(rt.settings.instagram_app_id and rt.settings.instagram_app_secret)

    def authorization_url(
        self, rt: Runtime, *, state: str, redirect_uri: str, verifier: str
    ) -> str:
        # Instagram Login has no PKCE: the verifier is not used. The app secret, which never
        # leaves the server, authenticates the exchange.
        query = {
            "response_type": "code",
            "client_id": rt.settings.instagram_app_id,
            "redirect_uri": redirect_uri,
            "scope": ",".join(INSTAGRAM_SCOPES),
            "state": state,
        }
        return f"{INSTAGRAM_AUTHORIZE_URL}?{urlencode(query)}"

    async def exchange(
        self, rt: Runtime, *, code: str, redirect_uri: str, verifier: str
    ) -> TokenSet:
        secret = self._secret(rt)
        response = await _send(
            rt,
            "POST",
            INSTAGRAM_TOKEN_URL,
            data={
                "client_id": rt.settings.instagram_app_id or "",
                "client_secret": secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                # Instagram ends its redirect with `#_`, which is not part of the code.
                "code": code.removesuffix("#_"),
            },
        )
        granted = _first(_json(response))
        short_lived = granted.get("access_token")
        # Before anything can log it: the token is masked from here on (EV-9).
        if isinstance(short_lived, str):
            register_secret(short_lived)
        if not response.is_success:
            raise _instagram_refusal(response)
        if not isinstance(short_lived, str) or not short_lived:
            raise ProviderUnavailable("instagram answered without an access token")
        tokens = await self._long_lived(
            rt,
            "/access_token",
            {
                "grant_type": "ig_exchange_token",
                "client_secret": secret,
                "access_token": short_lived,
            },
        )
        permissions = granted.get("permissions")
        if isinstance(permissions, str):
            permissions = permissions.split(",")
        scopes = [scope.strip() for scope in permissions or [] if isinstance(scope, str)]
        return TokenSet(
            credentials=tokens.credentials,
            scopes=[scope for scope in scopes if scope],
            expires_at=tokens.expires_at,
        )

    async def refresh(self, rt: Runtime, credentials: Mapping[str, Any]) -> TokenSet:
        access_token = credentials.get("access_token")
        if not access_token:
            raise GrantRejected("the connection has no access token")
        # A long-lived token refreshes itself; Instagram refuses one that has expired.
        return await self._long_lived(
            rt,
            "/refresh_access_token",
            {"grant_type": "ig_refresh_token", "access_token": access_token},
        )

    async def account(self, rt: Runtime, tokens: TokenSet) -> Account:
        response = await _send(
            rt,
            "GET",
            f"{INSTAGRAM_GRAPH_URL}/{INSTAGRAM_API_VERSION}/me",
            params={"fields": "user_id,username,account_type"},
            headers={"Authorization": f"Bearer {tokens.credentials['access_token']}"},
        )
        if not response.is_success:
            raise _instagram_refusal(response)
        data = _first(_json(response))
        user_id, username = data.get("user_id"), data.get("username")
        account_type = data.get("account_type")
        if isinstance(user_id, int) and not isinstance(user_id, bool):
            user_id = str(user_id)
        if not isinstance(user_id, str) or not user_id.isdigit() or not isinstance(username, str):
            raise ProviderUnavailable("instagram did not name the account")
        # What Instagram gave, as it gave it: the person and the operator see it in a refusal.
        # It is not a secret. A value that is not text is shown as no value.
        received = (
            account_type[:_ACCOUNT_TYPE_SHOWN_LENGTH] if isinstance(account_type, str) else None
        )
        normal = _account_type(account_type)
        if normal not in INSTAGRAM_PROFESSIONAL_ACCOUNT_TYPES:
            # The API publishes to Business and Creator accounts only (requirements §9).
            log.warning("instagram_account_not_professional", account_type=received)
            raise ValidationFailed(
                "instagram_account_not_professional",
                {
                    "channel": self.channel.value,
                    "account_type": received,
                    "message": (
                        "connect an Instagram Business or Creator account; "
                        "a personal account cannot be published to"
                    ),
                },
            )
        log.info("instagram_account_accepted", account_type=received)
        return Account(
            ref=user_id,
            # The account type is stored in its normal form, not in Instagram's letter case.
            settings={"user_id": user_id, "username": username, "account_type": normal},
        )

    def _secret(self, rt: Runtime) -> str:
        secret = rt.settings.instagram_app_secret
        return secret.get_secret_value() if secret is not None else ""

    async def _long_lived(self, rt: Runtime, path: str, params: dict[str, str]) -> TokenSet:
        response = await _send(rt, "GET", INSTAGRAM_GRAPH_URL + path, params=params)
        body = _json(response)
        access_token = body.get("access_token")
        # Before anything can log it: the token is masked from here on (EV-9).
        if isinstance(access_token, str):
            register_secret(access_token)
        if not response.is_success:
            raise _instagram_refusal(response)
        if not isinstance(access_token, str) or not access_token:
            raise ProviderUnavailable("instagram answered without an access token")
        expires_in = body.get("expires_in")
        return TokenSet(
            credentials={"access_token": access_token},
            scopes=[],
            expires_at=(
                rt.clock.now() + timedelta(seconds=expires_in)
                if isinstance(expires_in, int) and not isinstance(expires_in, bool)
                else None
            ),
        )


def _first(body: dict[str, Any]) -> dict[str, Any]:
    """Instagram's documentation shows some answers inside a one-element `data` list, and the
    API also gives them without it: both are read."""
    data = body.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return body


def _account_type(value: object) -> str | None:
    """The normal form of Instagram's `account_type`: lower case, with no white space at the
    ends. `None` if the answer has no account type."""
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


def _instagram_refusal(response: httpx.Response) -> Exception:
    """Why an Instagram call failed. Only the status, the error's type and its code are kept:
    the message could repeat what was sent."""
    body = _json(response)
    nested = body.get("error")
    # The Graph API nests its error; the token endpoint of `api.instagram.com` does not.
    error: dict[str, Any] = nested if isinstance(nested, dict) else body
    kind = error.get("type") or error.get("error_type")
    code = error.get("code")
    answer = " ".join(
        str(part) for part in (response.status_code, kind, code) if isinstance(part, str | int)
    )
    if code in _GRAPH_TOKEN_REJECTED:
        return GrantRejected(f"answered {answer}")
    passing = code in _GRAPH_PASSING or error.get("is_transient") is True
    if passing or response.status_code == 429 or response.status_code >= 500:
        return ProviderUnavailable(f"answered {answer}")
    return GrantRejected(f"answered {answer}")


PROVIDERS: dict[OAuthChannel, OAuthProvider] = {
    OAuthChannel.X: XProvider(),
    OAuthChannel.INSTAGRAM: InstagramProvider(),
}


def _provider(channel: OAuthChannel) -> OAuthProvider:
    return PROVIDERS[channel]


# --- The round trip ----------------------------------------------------------------------------


def redirect_uri(rt: Runtime, channel: OAuthChannel) -> str | None:
    """The callback URL registered with the platform, or None if it is not configured."""
    base = rt.settings.oauth_redirect_base_url
    if not base:
        return None
    return f"{base.rstrip('/')}/v1/connections/{channel.value}/oauth/callback"


def _configured_redirect_uri(rt: Runtime, provider: OAuthProvider) -> str:
    uri = redirect_uri(rt, provider.channel)
    if uri is None or not provider.is_configured(rt):
        raise Conflict("oauth_not_configured", {"channel": provider.channel.value})
    return uri


async def start(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: OAuthChannel,
    actor: Actor,
    return_url: str | None = None,
) -> tuple[str, OAuthState]:
    """Begin an OAuth round trip. Returns the authorisation URL and the stored state.
    `return_url` is the host's page that the callback sends the browser back to."""
    provider = _provider(channel)
    uri = _configured_redirect_uri(rt, provider)
    if return_url is not None and not _permitted(rt, return_url):
        # The address is not repeated: the host knows what it sent.
        raise ValidationFailed(
            "oauth_return_url_not_allowed",
            {
                "channel": channel.value,
                "message": "the return_url must be an http or https address on a permitted origin",
            },
        )
    now = rt.clock.now()
    # States nobody came back with.
    await session.execute(delete(OAuthState).where(OAuthState.expires_at <= now))
    verifier = secrets.token_urlsafe(64)
    state = OAuthState(
        id=uuid.uuid4(),
        state=secrets.token_urlsafe(32),
        organisation_id=organisation_id,
        channel=channel.value,
        # Encrypting it also masks it in every log record from here on (EV-9).
        verifier_enc=crypto.encrypt_credentials(rt.settings, {"verifier": verifier}),
        return_url=return_url,
        expires_at=now + timedelta(seconds=STATE_TTL_SECONDS),
        created_at=now,
    )
    session.add(state)
    await audit.record(
        session,
        organisation_id=organisation_id,
        action="connection.oauth_started",
        actor=actor,
        at=now,
        detail={"channel": channel.value},
    )
    await session.flush()
    log.info("oauth_started", channel=channel.value)
    url = provider.authorization_url(rt, state=state.state, redirect_uri=uri, verifier=verifier)
    return url, state


@dataclass(frozen=True)
class CallbackOutcome:
    """How a callback ended, and where the browser goes: the host's return address, with the
    result added (`return_to`), or, if it is `None`, the callback's own page."""

    result: OAuthResult
    return_to: str | None
    # For `instagram_account_not_professional`: the type that Instagram gave (issue #62). The
    # page shows it; the return address does not carry it.
    account_type: str | None = None


async def callback(
    rt: Runtime,
    session: AsyncSession,
    channel: OAuthChannel,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> CallbackOutcome:
    """The platform's redirect, with the values as the platform gave them. It always ends with
    a result: an error of the round trip is not raised, it is the result."""
    stored = await _take_state(rt, state)
    account_type = None
    try:
        known = _checked(rt, channel, stored)
        if error is not None:
            # The platform's error name is short and not a secret; anything else is not logged.
            name = error if error.isascii() and error.isidentifier() and len(error) <= 64 else None
            log.warning("oauth_consent_not_given", channel=channel.value, platform_error=name)
            result = (
                OAuthResult.CONSENT_DENIED
                if error == CONSENT_DENIED_ERROR
                else OAuthResult.EXCHANGE_FAILED
            )
            raise ValidationFailed(result.value, {"channel": channel.value})
        if not code or len(code) > MAX_CODE_LENGTH:
            raise ValidationFailed(OAuthResult.EXCHANGE_FAILED.value, {"channel": channel.value})
        await complete(rt, session, channel, known, code)
        result = OAuthResult.CONNECTED
    except ApiError as exc:
        # Nothing of a round trip that failed is stored.
        await session.rollback()
        result = _result_of(exc)
        if isinstance(exc.details, dict) and isinstance(exc.details.get("account_type"), str):
            account_type = exc.details["account_type"]
    return_to = _return_to(rt, stored, channel, result)
    log.info(
        "oauth_callback_result",
        channel=channel.value,
        result=result.value,
        returned=return_to is not None,
    )
    return CallbackOutcome(result=result, return_to=return_to, account_type=account_type)


async def complete(
    rt: Runtime, session: AsyncSession, channel: OAuthChannel, stored: OAuthState, code: str
) -> Connection:
    """Finish an OAuth round trip: exchange the code and store the connection. The organisation
    comes from the stored `state`, because the platform's redirect carries no API key."""
    provider = _provider(channel)
    # Only after the state is known: the redirect carries no API key, so before this point the
    # caller could be anyone, and a masked value is masked in every later log record.
    register_secret(code)
    uri = _configured_redirect_uri(rt, provider)
    try:
        verifier = crypto.decrypt_credentials(rt.settings, stored.verifier_enc or "")["verifier"]
    except (crypto.CredentialsUnreadable, KeyError):
        raise _state_invalid() from None
    try:
        tokens = await provider.exchange(rt, code=code, redirect_uri=uri, verifier=verifier)
        account = await provider.account(rt, tokens)
    except (GrantRejected, ClientRejected) as exc:
        log.warning("oauth_exchange_rejected", channel=channel.value, error=str(exc))
        raise ValidationFailed("oauth_exchange_failed", {"channel": channel.value}) from None
    except ProviderUnavailable as exc:
        log.warning("oauth_provider_unavailable", channel=channel.value, error=str(exc))
        raise UpstreamUnavailable(
            "oauth_provider_unavailable", {"channel": channel.value}
        ) from None
    connection = await service.save_connection(
        rt,
        session,
        stored.organisation_id,
        ConnectionChannel(channel.value),
        credentials=tokens.credentials,
        scopes=tokens.scopes,
        account_ref=account.ref,
        settings=account.settings,
        expires_at=tokens.expires_at,
    )
    # The redirect names no member of staff; the start of the round trip is audited with one.
    await audit.record(
        session,
        organisation_id=stored.organisation_id,
        action="connection.connected",
        actor=SYSTEM_ACTOR,
        at=rt.clock.now(),
        detail={"channel": channel.value},
    )
    return connection


async def _take_state(rt: Runtime, state: str | None) -> OAuthState | None:
    """Take the state out of the store, in a transaction of its own: whatever happens next, it
    cannot be used again. `None` if promo-tor does not know it (or it is used)."""
    if not state or len(state) > MAX_STATE_LENGTH:
        return None
    async with session_scope(rt.sessionmaker) as session:
        stored: OAuthState | None = await session.scalar(
            delete(OAuthState).where(OAuthState.state == state).returning(OAuthState)
        )
    return stored


def _checked(rt: Runtime, channel: OAuthChannel, stored: OAuthState | None) -> OAuthState:
    """The state, if it can finish this round trip. An unknown, used, expired or other
    channel's state is refused."""
    if stored is None or stored.channel != channel.value or stored.expires_at <= rt.clock.now():
        raise _state_invalid()
    return stored


def _state_invalid() -> ValidationFailed:
    return ValidationFailed("oauth_state_invalid", "the state is unknown, used or expired")


def _result_of(exc: ApiError) -> OAuthResult:
    try:
        return OAuthResult(exc.code)
    except ValueError:
        log.warning("oauth_callback_unexpected_error", error=exc.code)
        return OAuthResult.EXCHANGE_FAILED


def _permitted(rt: Runtime, url: str) -> bool:
    """Whether `url` can be a return address: its origin is in `oauth_return_origins`."""
    found = origin(url)
    return found is not None and found in rt.settings.oauth_return_origins


def _return_to(
    rt: Runtime, stored: OAuthState | None, channel: OAuthChannel, result: OAuthResult
) -> str | None:
    """The state's return address with `channel` and `result` added to its query, or `None`.
    Only a state that promo-tor knows has an address that can be trusted, and the origin is
    checked again: the permitted origins can change in the ten minutes of a round trip."""
    if stored is None or stored.return_url is None or not _permitted(rt, stored.return_url):
        return None
    parts = urlsplit(stored.return_url)
    query = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name not in ("channel", "result")
    ]
    query += [("channel", channel.value), ("result", result.value)]
    return urlunsplit(parts._replace(query=urlencode(query)))


# --- Token refresh -----------------------------------------------------------------------------


async def refresh_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: refresh tokens near expiry. A refresh that the platform refuses marks the
    connection `expired`; one that can be tried again waits for its `refresh_retry_at`."""
    horizon = now + timedelta(seconds=REFRESH_MARGIN_SECONDS)
    async with rt.sessionmaker() as session:
        due = (
            await session.execute(
                select(Connection.organisation_id, Connection.channel)
                .where(
                    Connection.status == ConnectionStatus.CONNECTED.value,
                    Connection.channel.in_([channel.value for channel in PROVIDERS]),
                    Connection.expires_at <= horizon,
                    Connection.refresh_retry_at.is_(None) | (Connection.refresh_retry_at <= now),
                )
                .order_by(Connection.expires_at)
            )
        ).all()
    for organisation_id, channel in due:
        try:
            await _refresh(
                rt, organisation_id, OAuthChannel(channel), margin_seconds=REFRESH_MARGIN_SECONDS
            )
        except (PermanentError, TransientError):
            # Counted and logged where it happened; the next connection is still refreshed.
            continue
        except Exception:
            log.exception("token_refresh_error", channel=channel)


async def fresh_credentials(
    rt: Runtime, organisation_id: uuid.UUID, channel: OAuthChannel
) -> tuple[Connection, dict[str, Any]]:
    """The connection and its credentials for an adapter about to call the platform, refreshed
    first if the token is at its end (the worker may have been down when it was due). Raises
    `PermanentError` (`connection_missing`, `connection_expired`) or `TransientError`."""
    async with rt.sessionmaker() as session:
        connection, credentials = await service.load_credentials(
            rt, session, organisation_id, ConnectionChannel(channel.value)
        )
    if not _expires_within(connection, rt.clock.now(), USE_MARGIN_SECONDS):
        return connection, credentials
    return await _refresh(rt, organisation_id, channel, margin_seconds=USE_MARGIN_SECONDS)


async def renew_rejected(
    rt: Runtime, organisation_id: uuid.UUID, channel: OAuthChannel, access_token: str
) -> None:
    """Refresh the tokens after the platform refused `access_token` before its time. Nothing is
    asked if the stored access token is already another one (refreshed by someone else). Raises
    `PermanentError` (`connection_expired`) if the platform refuses the refresh too, and
    `TransientError` if the refresh can be tried again."""
    await _refresh(rt, organisation_id, channel, rejected_token=access_token)


def _expires_within(connection: Connection, now: datetime, seconds: int) -> bool:
    if connection.expires_at is None:
        return False
    return connection.expires_at <= now + timedelta(seconds=seconds)


def refresh_retry_seconds(failures: int) -> int:
    """The wait after `failures` refreshes in a row that can be tried again: 1, 2, 4 … ≤ 60 min."""
    return int(
        min(REFRESH_RETRY_BASE_SECONDS * 2 ** max(failures - 1, 0), REFRESH_RETRY_MAX_SECONDS)
    )


# The refreshes that are running (see `_refresh`).
_refreshes: set[asyncio.Future[Any]] = set()


async def _refresh(
    rt: Runtime,
    organisation_id: uuid.UUID,
    channel: OAuthChannel,
    *,
    margin_seconds: int | None = None,
    rejected_token: str | None = None,
) -> tuple[Connection, dict[str, Any]]:
    """Refresh one connection's tokens. Once the platform has answered, its new tokens are the
    only ones that work, so the refresh goes on to store them even if the caller is cancelled
    (a shutdown, a time limit)."""
    task = asyncio.ensure_future(
        _refresh_locked(
            rt,
            organisation_id,
            channel,
            margin_seconds=margin_seconds,
            rejected_token=rejected_token,
        )
    )
    # The event loop keeps only a weak reference to a task: this set keeps a refresh whose
    # caller was cancelled until it ends, and lets a shutdown wait for it (`wait_for_refreshes`).
    _refreshes.add(task)
    task.add_done_callback(_refresh_done)
    return await asyncio.shield(task)


def _refresh_done(task: asyncio.Future[Any]) -> None:
    _refreshes.discard(task)
    # A caller that was cancelled does not read the result: this reads it, so that asyncio does
    # not report it as an error that nobody saw.
    if not task.cancelled():
        task.exception()


async def wait_for_refreshes() -> None:
    """Wait for the refreshes that are still running, also those whose caller was cancelled, so
    that a shutdown does not close the database or the HTTP client under them."""
    pending = [task for task in _refreshes if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _refresh_locked(
    rt: Runtime,
    organisation_id: uuid.UUID,
    channel: OAuthChannel,
    *,
    margin_seconds: int | None,
    rejected_token: str | None,
) -> tuple[Connection, dict[str, Any]]:
    """Refresh one connection's tokens, holding its row lock: X's refresh tokens work once, so
    two refreshes must never run side by side, in one process or in two. The new tokens are
    stored in the transaction that holds the lock."""
    provider = _provider(channel)
    store_channel = ConnectionChannel(channel.value)
    rejected: str | None = None
    failed: str | None = None
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            select(Connection.id)
            .where(
                Connection.organisation_id == organisation_id,
                Connection.channel == channel.value,
            )
            .with_for_update()
        )
        connection, credentials = await service.load_credentials(
            rt, session, organisation_id, store_channel
        )
        now = rt.clock.now()
        if rejected_token is not None:
            needed = credentials.get("access_token") == rejected_token
        else:
            needed = _expires_within(connection, now, margin_seconds or 0)
        if not needed:
            # Refreshed by someone else while this waited for the lock.
            return connection, credentials
        if connection.refresh_retry_at is not None and connection.refresh_retry_at > now:
            # The last refresh failed: it is not tried again before its time.
            raise TransientError(
                f"the {channel.value} token refresh is tried again at "
                f"{connection.refresh_retry_at.isoformat()}"
            )
        try:
            tokens = await provider.refresh(rt, credentials)
        except (ProviderUnavailable, ClientRejected) as exc:
            # The tokens may still be good: tried again after a wait that grows.
            failures = connection.refresh_failures + 1
            retry_at = now + timedelta(seconds=refresh_retry_seconds(failures))
            await service.record_refresh_failure(
                rt, session, organisation_id, store_channel, retry_at
            )
            TOKEN_REFRESH_FAILURES.labels(channel=channel.value).inc()
            failed = str(exc)
            if isinstance(exc, ClientRejected):
                # Not the connection's fault: the deployment's client ID or secret is refused.
                log.error(
                    "token_refresh_client_rejected",
                    channel=channel.value,
                    error=failed,
                    failures=failures,
                    retry_at=retry_at.isoformat(),
                )
            else:
                log.warning(
                    "token_refresh_failed",
                    channel=channel.value,
                    error=failed,
                    failures=failures,
                    retry_at=retry_at.isoformat(),
                )
        except GrantRejected as exc:
            rejected = str(exc)
            await service.mark_expired(rt, session, organisation_id, store_channel)
        else:
            connection = await service.save_connection(
                rt,
                session,
                organisation_id,
                store_channel,
                credentials={**credentials, **tokens.credentials},
                scopes=tokens.scopes or connection.scopes,
                account_ref=connection.account_ref,
                settings=connection.settings,
                expires_at=tokens.expires_at,
            )
            log.info("token_refreshed", channel=channel.value)
            return connection, {**credentials, **tokens.credentials}
    if failed is not None:
        # Committed with its retry time before this is raised.
        raise TransientError(f"the {channel.value} token could not be refreshed: {failed}")
    # Committed as `expired` before this is raised (FR-7). Logged once: an expired connection
    # is not refreshed again.
    TOKEN_REFRESH_FAILURES.labels(channel=channel.value).inc()
    log.warning("token_refresh_failed", channel=channel.value, error=rejected, final=True)
    raise PermanentError(
        FailureCode.CONNECTION_EXPIRED,
        f"the {channel.value} connection could not be refreshed; connect it again",
    )
