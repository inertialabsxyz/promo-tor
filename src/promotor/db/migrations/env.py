"""Alembic environment. Frozen.

Migrations run as a release step against `Settings.database_url_direct` (the unpooled endpoint),
falling back to `database_url`. Tests pass an open connection through `config.attributes`.
"""

from alembic import context
from sqlalchemy import Connection, create_engine, pool

from promotor.config import get_settings
from promotor.db.models import Base

target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = create_engine(get_settings().migration_database_url, poolclass=pool.NullPool)
    with engine.connect() as engine_connection:
        _run(engine_connection)
        engine_connection.commit()
    engine.dispose()


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().migration_database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
