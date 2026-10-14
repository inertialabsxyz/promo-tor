"""The initial Alembic migration (architecture §4)."""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from promotor.config import Settings
from promotor.db.models import Base

ROOT = Path(__file__).parents[2]

# Every table in architecture §4.
TABLES = {
    "organisations", "api_keys", "events", "campaigns", "campaign_items", "content_versions",
    "blobs", "approvals", "publish_attempts", "hosted_assets", "connections", "oauth_states",
    "webhook_outbox", "webhook_receipts", "audit_log", "sales_snapshots", "metric_samples",
    "agent_runs", "proposals", "metric_holds",
}  # fmt: skip


@pytest.fixture
def empty_schema() -> Iterator[Connection]:
    """A connection whose search path is a new, empty schema."""
    schema = f"migrate_{uuid.uuid4().hex[:12]}"
    engine = create_engine(Settings(_env_file=None).database_url, poolclass=NullPool)  # type: ignore[call-arg]
    try:
        connection = engine.connect()
    except OperationalError as exc:
        pytest.fail(f"Postgres is not reachable ({exc.orig}). Start it with `make db-up`.")
    connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    connection.execute(text(f'SET search_path TO "{schema}"'))
    connection.commit()
    yield connection
    connection.rollback()
    connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    connection.commit()
    connection.close()
    engine.dispose()


def _config(connection: Connection) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "src/promotor/db/migrations"))
    config.attributes["connection"] = connection
    return config


def test_the_migration_applies_to_an_empty_database_and_creates_every_table(
    empty_schema: Connection,
) -> None:
    command.upgrade(_config(empty_schema), "head")
    tables = set(inspect(empty_schema).get_table_names())
    assert tables - {"alembic_version"} == TABLES
    assert set(Base.metadata.tables) == TABLES


def test_the_migrated_schema_matches_the_models(empty_schema: Connection) -> None:
    command.upgrade(_config(empty_schema), "head")
    context = MigrationContext.configure(empty_schema, opts={"compare_type": True})
    assert compare_metadata(context, Base.metadata) == []


def test_the_circular_item_version_keys_both_exist(empty_schema: Connection) -> None:
    command.upgrade(_config(empty_schema), "head")
    inspector = inspect(empty_schema)
    item_keys = {key["referred_table"] for key in inspector.get_foreign_keys("campaign_items")}
    assert {"campaigns", "content_versions", "campaign_items"} <= item_keys
    version_keys = {key["referred_table"] for key in inspector.get_foreign_keys("content_versions")}
    assert version_keys == {"campaign_items"}


def test_the_migration_can_be_reversed(empty_schema: Connection) -> None:
    config = _config(empty_schema)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    assert set(inspect(empty_schema).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")


def test_every_table_has_a_uuid_key_and_only_timezone_aware_timestamps() -> None:
    for table in Base.metadata.tables.values():
        [key] = table.primary_key.columns
        assert (key.name, key.type.python_type) == ("id", uuid.UUID), table.name
        for column in table.columns:
            if "DateTime" in type(column.type).__name__:
                assert column.type.impl.timezone is True, f"{table.name}.{column.name}"  # type: ignore[attr-defined]


def _slot_source_check(connection: Connection) -> str:
    [check] = [
        constraint["sqltext"]
        for constraint in inspect(connection).get_check_constraints("campaign_items")
        if constraint["name"] == "ck_campaign_items_slot_source"
    ]
    return str(check)


def test_the_passed_slot_source_is_allowed_and_reverts_to_default(
    empty_schema: Connection,
) -> None:
    # Issue 68: a default slot that had passed when it was computed is stored as `passed`.
    config = _config(empty_schema)
    command.upgrade(config, "0002")
    assert "passed" not in _slot_source_check(empty_schema)
    command.upgrade(config, "0003")
    assert "'passed'" in _slot_source_check(empty_schema)
    command.downgrade(config, "0002")
    assert "passed" not in _slot_source_check(empty_schema)
