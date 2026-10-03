"""Connecting, listing and disconnecting a channel (architecture §7, §13; FR-7)."""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select
from tests.emailing import (
    API_KEY,
    FROM_ADDRESS,
    connect_email,
    list_connections,
    put_email_connection,
)
from tests.fakes.clock import FakeClock
from tests.helpers import Org, make_org

from promotor.auth import SYSTEM_ACTOR
from promotor.channels.base import PermanentError
from promotor.config import Settings
from promotor.connections import crypto, service
from promotor.db.models import Connection
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel, FailureCode

RESPONSE_FIELDS = {
    "channel",
    "status",
    "account_ref",
    "scopes",
    "settings",
    "expires_at",
    "created_at",
    "updated_at",
}


async def _row(rt: Runtime, org: Org, channel: str = "email") -> Connection | None:
    async with rt.sessionmaker() as session:
        return await session.scalar(
            select(Connection).where(
                Connection.organisation_id == org.id, Connection.channel == channel
            )
        )


def _with_keys(rt: Runtime, *keys: str) -> Settings:
    """The runtime's settings with other encryption keys, newest first."""
    return rt.settings.model_copy(update={"credentials_encryption_keys": SecretStr(",".join(keys))})


async def _audit(client: httpx.AsyncClient, org: Org) -> list[dict[str, Any]]:
    response = await client.get("/v1/audit", headers=org.headers)
    entries: list[dict[str, Any]] = response.json()["entries"]
    return [entry for entry in entries if entry["action"].startswith("connection.")]


async def test_an_organisation_starts_with_no_connections(
    client: httpx.AsyncClient, org: Org
) -> None:
    assert await list_connections(client, org) == []


async def test_connecting_email_stores_the_key_encrypted_and_answers_without_it(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    body = await connect_email(client, org)

    assert set(body) == RESPONSE_FIELDS
    assert body["channel"] == "email"
    assert body["status"] == "connected"
    assert body["account_ref"] == FROM_ADDRESS
    assert body["scopes"] == []
    assert body["settings"] == {"provider": "resend", "from_address": FROM_ADDRESS}
    assert body["expires_at"] is None
    assert API_KEY not in str(body)

    row = await _row(rt, org)
    assert row is not None
    assert API_KEY not in row.credentials_enc
    assert row.credentials_enc not in str(body)
    assert crypto.decrypt_credentials(rt.settings, row.credentials_enc) == {"api_key": API_KEY}


async def test_listing_connections_shows_status_account_and_scopes_and_no_key_material(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)
    response = await client.get("/v1/connections", headers=org.headers)

    assert response.status_code == 200
    [connection] = response.json()["connections"]
    assert set(connection) == RESPONSE_FIELDS
    assert (connection["channel"], connection["status"]) == ("email", "connected")
    row = await _row(rt, org)
    assert row is not None
    for secret in (API_KEY, row.credentials_enc):
        assert secret not in response.text


async def test_connecting_again_replaces_the_key_and_reconnects(
    client: httpx.AsyncClient, org: Org, rt: Runtime, clock: FakeClock
) -> None:
    first = await connect_email(client, org)
    before = await _row(rt, org)
    async with session_scope(rt.sessionmaker) as session:
        await service.mark_expired(rt, session, org.id, ConnectionChannel.EMAIL)
    clock.advance(timedelta(hours=1))

    second = await connect_email(
        client, org, api_key="re_another_key_0123456789", from_address="news@centre.test"
    )

    after = await _row(rt, org)
    assert before is not None and after is not None
    # Still one connection per organisation and channel.
    assert after.id == before.id
    assert len(await list_connections(client, org)) == 1
    assert second["status"] == "connected"
    assert second["account_ref"] == "news@centre.test"
    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] > first["updated_at"]
    assert crypto.decrypt_credentials(rt.settings, after.credentials_enc) == {
        "api_key": "re_another_key_0123456789"
    }


async def test_disconnecting_removes_the_connection_and_its_credentials(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)

    response = await client.delete("/v1/connections/email", headers=org.headers)

    assert response.status_code == 204
    assert response.content == b""
    assert await list_connections(client, org) == []
    assert await _row(rt, org) is None


@pytest.mark.parametrize("channel", ["email", "x", "instagram"])
async def test_disconnecting_a_channel_that_is_not_connected_is_a_404(
    client: httpx.AsyncClient, org: Org, channel: str
) -> None:
    response = await client.delete(f"/v1/connections/{channel}", headers=org.headers)
    assert response.status_code == 404
    assert response.json() == {"error": "connection_not_found", "details": {"channel": channel}}


async def test_an_unknown_channel_is_a_400(client: httpx.AsyncClient, org: Org) -> None:
    response = await client.delete("/v1/connections/pigeon", headers=org.headers)
    assert response.status_code == 400


@pytest.mark.parametrize(
    "from_address",
    [
        "not an address",
        "news@centre",
        "news@centre.test, other@centre.test",
        "The Centre <news@centre.test",
        "The Centre <news@centre.test>\r\nBcc: someone@else.test",
        "<news@centre.test>",
    ],
)
async def test_a_from_address_that_is_not_one_sender_is_a_400_and_nothing_is_stored(
    client: httpx.AsyncClient, org: Org, rt: Runtime, from_address: str
) -> None:
    response = await put_email_connection(
        client, org, {"api_key": API_KEY, "from_address": from_address}
    )

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "validation_error"
    assert [detail["loc"] for detail in body["details"]] == [["body", "from_address"]]
    # Neither the key nor the value sent is echoed.
    assert API_KEY not in response.text
    assert from_address.splitlines()[0] not in response.text
    assert await _row(rt, org) is None


@pytest.mark.parametrize(
    "body",
    [
        {"from_address": FROM_ADDRESS},
        {"api_key": API_KEY},
        {"api_key": "   ", "from_address": FROM_ADDRESS},
        {"api_key": API_KEY, "from_address": FROM_ADDRESS, "recipients": ["maria@example.org"]},
    ],
)
async def test_a_malformed_connect_request_is_a_400(
    client: httpx.AsyncClient, org: Org, rt: Runtime, body: dict[str, Any]
) -> None:
    response = await put_email_connection(client, org, body)
    assert response.status_code == 400
    assert API_KEY not in response.text
    assert await _row(rt, org) is None


@pytest.mark.parametrize(
    "api_key",
    [
        # A line break inside a pasted key: the HTTP client refuses the header, and names it.
        "re_test_Zk3vQ9pLm2Xa\n7Tn4Rb8Wc1Yd",
        "re_test_Zk3vQ9pLm2Xa 7Tn4Rb8Wc1Yd",
        "re_test_Zk3vQ9pLm2Xa\t7Tn4Rb8Wc1Yd",
        "re_test_Zk3vQ9pLm2Xa\x7f7Tn4Rb8Wc1Yd",
        # Not ASCII: it cannot be encoded into a header at all.
        "re_test_Zk3vQ9pLm2Xaé7Tn4Rb8Wc1Yd",
    ],
)
async def test_a_key_that_cannot_be_sent_in_a_header_is_a_400_and_nothing_is_stored(
    client: httpx.AsyncClient, org: Org, rt: Runtime, api_key: str
) -> None:
    """Such a key would never reach Resend: every send would end in a client-side error, the
    item would wait out the grace window instead of failing with `connection_expired`, and the
    error would carry part of the key (EV-9)."""
    response = await put_email_connection(
        client, org, {"api_key": api_key, "from_address": FROM_ADDRESS}
    )

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "validation_error"
    assert [detail["loc"] for detail in body["details"]] == [["body", "api_key"]]
    assert "re_test_Zk3vQ9pLm2Xa" not in response.text
    assert "7Tn4Rb8Wc1Yd" not in response.text
    assert await _row(rt, org) is None


async def test_whitespace_around_a_pasted_key_is_dropped(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org, api_key=f"  {API_KEY}\n")
    row = await _row(rt, org)
    assert row is not None
    assert crypto.decrypt_credentials(rt.settings, row.credentials_enc) == {"api_key": API_KEY}


@pytest.mark.parametrize(
    "from_address", ["news@centre.test", "The Centre <news@centre.test>", "  news@centre.test  "]
)
async def test_a_plain_or_named_sender_is_accepted(
    client: httpx.AsyncClient, org: Org, from_address: str
) -> None:
    body = await connect_email(client, org, from_address=from_address)
    assert body["settings"]["from_address"] == from_address.strip()


async def test_connections_need_an_api_key(client: httpx.AsyncClient, org: Org) -> None:
    for method, path in (
        ("GET", "/v1/connections"),
        ("PUT", "/v1/connections/email"),
        ("DELETE", "/v1/connections/email"),
    ):
        body = {"api_key": API_KEY, "from_address": FROM_ADDRESS} if method == "PUT" else None
        response = await client.request(method, path, json=body)
        assert response.status_code == 401, (method, path)


async def test_one_organisations_connection_is_invisible_to_another(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)
    other = await make_org(rt, "Another centre")

    assert await list_connections(client, other) == []
    response = await client.delete("/v1/connections/email", headers=other.headers)
    assert response.status_code == 404
    # The first organisation's connection is untouched.
    assert len(await list_connections(client, org)) == 1


async def test_connecting_and_disconnecting_are_audited_without_the_key(
    client: httpx.AsyncClient, org: Org
) -> None:
    await connect_email(client, org)
    await client.delete("/v1/connections/email", headers=org.headers)

    entries = await _audit(client, org)
    assert sorted(entry["action"] for entry in entries) == [
        "connection.connected",
        "connection.disconnected",
    ]
    for entry in entries:
        assert (entry["actor_type"], entry["actor_ref"]) == ("staff", "staff-42")
        assert entry["detail"] == {"channel": "email"}


# --- The store, as adapters and the OAuth flows use it ----------------------------------------


async def test_credentials_are_handed_to_an_adapter_decrypted(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)
    async with rt.sessionmaker() as session:
        connection, credentials = await service.load_credentials(
            rt, session, org.id, ConnectionChannel.EMAIL
        )
    assert credentials == {"api_key": API_KEY}
    assert connection.settings["from_address"] == FROM_ADDRESS


async def test_a_missing_connection_cannot_be_loaded(rt: Runtime, org: Org) -> None:
    async with rt.sessionmaker() as session:
        with pytest.raises(PermanentError) as raised:
            await service.load_credentials(rt, session, org.id, ConnectionChannel.EMAIL)
    assert raised.value.failure_code == FailureCode.CONNECTION_MISSING


@pytest.mark.parametrize(
    ("mark", "status"), [(service.mark_expired, "expired"), (service.mark_revoked, "revoked")]
)
async def test_an_expired_or_revoked_connection_is_shown_as_such_and_cannot_be_loaded(
    client: httpx.AsyncClient, org: Org, rt: Runtime, mark: Any, status: str
) -> None:
    await connect_email(client, org)
    async with session_scope(rt.sessionmaker) as session:
        await mark(rt, session, org.id, ConnectionChannel.EMAIL)
        # Marking twice records it once.
        await mark(rt, session, org.id, ConnectionChannel.EMAIL)

    [connection] = await list_connections(client, org)
    assert connection["status"] == status
    async with rt.sessionmaker() as session:
        with pytest.raises(PermanentError) as raised:
            await service.load_credentials(rt, session, org.id, ConnectionChannel.EMAIL)
    assert raised.value.failure_code == FailureCode.CONNECTION_EXPIRED
    assert status in str(raised.value)
    marks = [e for e in await _audit(client, org) if e["action"] == f"connection.{status}"]
    assert [(e["actor_type"], e["detail"]) for e in marks] == [("system", {"channel": "email"})]


async def test_marking_a_channel_that_is_not_connected_does_nothing(rt: Runtime, org: Org) -> None:
    async with session_scope(rt.sessionmaker) as session:
        await service.mark_expired(rt, session, org.id, ConnectionChannel.X)
    assert await _row(rt, org, "x") is None


async def test_a_connection_encrypted_under_a_retired_key_must_be_connected_again(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)
    rt.settings = _with_keys(rt, Fernet.generate_key().decode())
    async with rt.sessionmaker() as session:
        with pytest.raises(PermanentError) as raised:
            await service.load_credentials(rt, session, org.id, ConnectionChannel.EMAIL)
    assert raised.value.failure_code == FailureCode.CONNECTION_EXPIRED


async def test_a_connection_survives_key_rotation(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    await connect_email(client, org)
    old = rt.settings.encryption_keys()[0]
    rt.settings = _with_keys(rt, Fernet.generate_key().decode(), old)
    async with rt.sessionmaker() as session:
        _, credentials = await service.load_credentials(
            rt, session, org.id, ConnectionChannel.EMAIL
        )
    assert credentials == {"api_key": API_KEY}


async def test_the_store_is_channel_neutral(rt: Runtime, org: Org, clock: FakeClock) -> None:
    """What the OAuth flows (A.5, A.6) will store: tokens, scopes, an account and an expiry."""
    expires_at = clock.now() + timedelta(hours=2)
    credentials = {"access_token": "at_0123456789abcdef", "refresh_token": "rt_0123456789abcdef"}
    async with session_scope(rt.sessionmaker) as session:
        saved = await service.save_connection(
            rt,
            session,
            org.id,
            ConnectionChannel.X,
            credentials=credentials,
            scopes=["tweet.read", "tweet.write"],
            account_ref="@thecentre",
            settings={},
            expires_at=expires_at,
        )
    assert saved.status == "connected"

    async with rt.sessionmaker() as session:
        [listed] = await service.list_connections(rt, session, org.id)
        connection, loaded = await service.load_credentials(
            rt, session, org.id, ConnectionChannel.X
        )
    assert listed.id == connection.id == saved.id
    assert loaded == credentials
    assert (connection.scopes, connection.account_ref) == (
        ["tweet.read", "tweet.write"],
        "@thecentre",
    )
    assert connection.expires_at == expires_at
    assert "at_0123456789abcdef" not in connection.credentials_enc

    async with session_scope(rt.sessionmaker) as session:
        await service.disconnect(rt, session, org.id, ConnectionChannel.X, SYSTEM_ACTOR)
    assert await _row(rt, org, "x") is None
