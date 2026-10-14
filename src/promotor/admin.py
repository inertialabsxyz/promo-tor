"""Admin CLI: create an organisation, issue an API key, set its webhooks and its language
(architecture §19.10).

    python -m promotor.admin create-org --name "Test centre" [--host-webhook-url URL] [--locale es]
    python -m promotor.admin issue-key --org <organisation id> [--label LABEL]
    python -m promotor.admin set-webhook --org <organisation id> [--host-webhook-url URL]
    python -m promotor.admin set-locale --org <organisation id> --locale es

The locale is the language of the fixed text of the organisation's public pages: `en` (the
default) or `es`. A change applies to new landing content only (architecture §12).

A key or secret is printed once, when it is created. Only the key's hash and the secrets'
ciphertext are stored, so neither can be shown again (NFR-3).
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from promotor import auth
from promotor.db.models import Organisation
from promotor.db.session import session_scope
from promotor.runtime import Runtime, build_runtime
from promotor.schemas.enums import Locale


async def create_organisation(
    rt: Runtime,
    session: AsyncSession,
    *,
    name: str,
    host_webhook_url: str | None = None,
    locale: Locale = Locale.EN,
) -> tuple[Organisation, str, dict[str, str]]:
    """Create an organisation with its first API key.

    Returns the organisation, the API key and any webhook secrets generated. Webhook secrets are
    only generated when credential encryption is configured.
    """
    now = rt.clock.now()
    organisation = Organisation(id=uuid.uuid4(), name=name, locale=locale.value, created_at=now)
    session.add(organisation)
    await session.flush()
    api_key = await auth.issue_api_key(session, organisation.id, label="initial", now=now)
    secrets: dict[str, str] = {}
    if rt.settings.encryption_keys():
        secrets = await set_webhook(rt, session, organisation, host_webhook_url=host_webhook_url)
    return organisation, api_key, secrets


async def set_webhook(
    rt: Runtime, session: AsyncSession, organisation: Organisation, *, host_webhook_url: str | None
) -> dict[str, str]:
    """Generate the organisation's webhook secrets, replacing any it had.

    `inbound_webhook_secret` signs what the host sends to promo-tor; `host_webhook_secret` signs
    what promo-tor sends to `host_webhook_url`.
    """
    secrets = {"inbound_webhook_secret": auth.generate_webhook_secret()}
    organisation.inbound_webhook_secret_enc = auth.encrypt_secret(
        rt.settings, secrets["inbound_webhook_secret"]
    )
    if host_webhook_url is not None:
        secrets["host_webhook_secret"] = auth.generate_webhook_secret()
        organisation.host_webhook_url = host_webhook_url
        organisation.host_webhook_secret_enc = auth.encrypt_secret(
            rt.settings, secrets["host_webhook_secret"]
        )
    await session.flush()
    return secrets


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m promotor.admin", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-org", help="create an organisation and its first API key")
    create.add_argument("--name", required=True)
    create.add_argument("--host-webhook-url")
    create.add_argument("--locale", type=Locale, choices=list(Locale), default=Locale.EN)

    issue = commands.add_parser("issue-key", help="issue another API key for an organisation")
    issue.add_argument("--org", required=True, type=uuid.UUID)
    issue.add_argument("--label")

    webhook = commands.add_parser("set-webhook", help="generate an organisation's webhook secrets")
    webhook.add_argument("--org", required=True, type=uuid.UUID)
    webhook.add_argument("--host-webhook-url")

    language = commands.add_parser(
        "set-locale", help="set the language of an organisation's public pages"
    )
    language.add_argument("--org", required=True, type=uuid.UUID)
    language.add_argument("--locale", required=True, type=Locale, choices=list(Locale))
    return parser


async def _run(args: argparse.Namespace) -> int:
    rt = build_runtime()
    try:
        async with session_scope(rt.sessionmaker) as session:
            if args.command == "create-org":
                organisation, api_key, secrets = await create_organisation(
                    rt,
                    session,
                    name=args.name,
                    host_webhook_url=args.host_webhook_url,
                    locale=args.locale,
                )
                print(f"organisation_id: {organisation.id}")
                print(f"api_key: {api_key}")
                _print_secrets(secrets)
                if not secrets:
                    print(
                        "note: PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS is not set, so no webhook "
                        "secrets were generated; set it and run set-webhook.",
                        file=sys.stderr,
                    )
                print("\nStore these now: they are not shown again.", file=sys.stderr)
                return 0

            organisation_row = await session.get(Organisation, args.org)
            if organisation_row is None:
                print(f"error: no organisation {args.org}", file=sys.stderr)
                return 1
            if args.command == "set-locale":
                organisation_row.locale = args.locale.value
                print(f"locale: {organisation_row.locale}")
                return 0
            if args.command == "issue-key":
                api_key = await auth.issue_api_key(
                    session, organisation_row.id, label=args.label, now=rt.clock.now()
                )
                print(f"api_key: {api_key}")
            else:
                try:
                    secrets = await set_webhook(
                        rt, session, organisation_row, host_webhook_url=args.host_webhook_url
                    )
                except auth.EncryptionNotConfigured as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 1
                _print_secrets(secrets)
            print("\nStore these now: they are not shown again.", file=sys.stderr)
            return 0
    finally:
        await rt.aclose()


def _print_secrets(secrets: dict[str, str]) -> None:
    for name, value in secrets.items():
        print(f"{name}: {value}")


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
