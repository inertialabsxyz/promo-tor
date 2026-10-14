"""The admin CLI: create an organisation, issue a key, set webhooks (architecture §19.10)."""

import dataclasses
import re
import uuid

import httpx
import pytest
from sqlalchemy import select

from promotor import admin, auth
from promotor.db.models import ApiKey, Organisation
from promotor.runtime import Runtime


@pytest.fixture
def cli(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> Runtime:
    """Point the CLI at the test database; its runtime is closed by the command, as in life."""

    def build() -> Runtime:
        return dataclasses.replace(rt, http=httpx.AsyncClient(), adapters={})

    monkeypatch.setattr(admin, "build_runtime", build)
    return rt


def _field(output: str, name: str) -> str:
    match = re.search(rf"^{name}: (\S+)$", output, re.MULTILINE)
    assert match, output
    return match.group(1)


async def test_create_org_prints_an_organisation_id_and_an_api_key_once(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        await admin._run(admin._parser().parse_args(["create-org", "--name", "Test centre"])) == 0
    )
    captured = capsys.readouterr()
    organisation_id = uuid.UUID(_field(captured.out, "organisation_id"))
    api_key = _field(captured.out, "api_key")
    assert captured.out.count(api_key) == 1
    assert "not shown again" in captured.err

    async with cli.sessionmaker() as session:
        organisation = await session.get_one(Organisation, organisation_id)
        [key] = (await session.scalars(select(ApiKey))).all()
    assert organisation.name == "Test centre"
    # Only the hash is stored.
    assert key.key_hash == auth.hash_api_key(api_key)
    assert key.organisation_id == organisation_id

    # The key authenticates as that organisation.
    async with cli.sessionmaker() as session:
        authenticated = await auth.authenticate(session, f"Bearer {api_key}")
    assert authenticated.organisation_id == organisation_id


async def test_create_org_generates_webhook_secrets_stored_only_as_ciphertext(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["create-org", "--name", "Centre", "--host-webhook-url", "https://host.test/hook"]
    assert await admin._run(admin._parser().parse_args(args)) == 0
    out = capsys.readouterr().out
    inbound = _field(out, "inbound_webhook_secret")
    outbound = _field(out, "host_webhook_secret")
    assert inbound != outbound

    async with cli.sessionmaker() as session:
        [organisation] = (await session.scalars(select(Organisation))).all()
    assert organisation.host_webhook_url == "https://host.test/hook"
    for secret, stored in (
        (inbound, organisation.inbound_webhook_secret_enc),
        (outbound, organisation.host_webhook_secret_enc),
    ):
        assert stored is not None and secret not in stored
        assert auth.decrypt_secret(cli.settings, stored) == secret


async def test_create_org_works_without_encryption_keys_but_makes_no_secrets(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.settings.credentials_encryption_keys = None
    assert await admin._run(admin._parser().parse_args(["create-org", "--name", "Centre"])) == 0
    captured = capsys.readouterr()
    assert "api_key: ptk_" in captured.out
    assert "webhook_secret" not in captured.out
    assert "PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS is not set" in captured.err
    async with cli.sessionmaker() as session:
        [organisation] = (await session.scalars(select(Organisation))).all()
    assert organisation.inbound_webhook_secret_enc is None


async def test_issue_key_and_set_webhook_for_an_existing_organisation(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    await admin._run(admin._parser().parse_args(["create-org", "--name", "Centre"]))
    first = capsys.readouterr().out
    organisation_id = _field(first, "organisation_id")

    assert (
        await admin._run(
            admin._parser().parse_args(["issue-key", "--org", organisation_id, "--label", "ci"])
        )
        == 0
    )
    second_key = _field(capsys.readouterr().out, "api_key")
    assert second_key != _field(first, "api_key")
    async with cli.sessionmaker() as session:
        authenticated = await auth.authenticate(session, f"Bearer {second_key}")
    assert (str(authenticated.organisation_id), authenticated.label) == (organisation_id, "ci")

    assert (
        await admin._run(
            admin._parser().parse_args(
                [
                    "set-webhook",
                    "--org",
                    organisation_id,
                    "--host-webhook-url",
                    "https://host.test/h",
                ]
            )
        )
        == 0
    )
    rotated = capsys.readouterr().out
    # Rotating replaces the inbound secret.
    assert _field(rotated, "inbound_webhook_secret") != _field(first, "inbound_webhook_secret")
    assert _field(rotated, "host_webhook_secret").startswith("whsec_")


async def test_commands_for_an_unknown_organisation_fail(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    args = admin._parser().parse_args(["issue-key", "--org", str(uuid.uuid4())])
    assert await admin._run(args) == 1
    assert "no organisation" in capsys.readouterr().err


def test_the_cli_needs_a_command_and_a_name() -> None:
    for argv in ([], ["create-org"], ["issue-key", "--org", "not-a-uuid"]):
        with pytest.raises(SystemExit):
            admin._parser().parse_args(argv)


async def test_the_locale_of_an_organisation_is_english_unless_set(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["create-org", "--name", "Centre", "--locale", "es"]
    assert await admin._run(admin._parser().parse_args(args)) == 0
    spanish = uuid.UUID(_field(capsys.readouterr().out, "organisation_id"))
    assert await admin._run(admin._parser().parse_args(["create-org", "--name", "Other"])) == 0
    english = uuid.UUID(_field(capsys.readouterr().out, "organisation_id"))

    async with cli.sessionmaker() as session:
        assert (await session.get_one(Organisation, spanish)).locale == "es"
        assert (await session.get_one(Organisation, english)).locale == "en"


async def test_set_locale_changes_the_language_of_the_public_pages(
    cli: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await admin._run(admin._parser().parse_args(["create-org", "--name", "Centre"])) == 0
    organisation_id = _field(capsys.readouterr().out, "organisation_id")

    args = ["set-locale", "--org", organisation_id, "--locale", "es"]
    assert await admin._run(admin._parser().parse_args(args)) == 0
    assert _field(capsys.readouterr().out, "locale") == "es"
    async with cli.sessionmaker() as session:
        assert (await session.get_one(Organisation, uuid.UUID(organisation_id))).locale == "es"


def test_set_locale_refuses_a_language_with_no_text() -> None:
    with pytest.raises(SystemExit):
        admin._parser().parse_args(["set-locale", "--org", str(uuid.uuid4()), "--locale", "fr"])
