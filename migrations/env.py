"""Alembic setup. Everything, including the version table, lives in the `it_ops` schema."""

from alembic import context
from sqlalchemy import NullPool, create_engine, text

from it_copilot.core.database import CONNECT_TIMEOUT_S, migration_url
from it_copilot.operations.models import SCHEMA, Base


def include_name(name, type_, parent_names):  # never look at other schemas in the database
    return name == SCHEMA if type_ == "schema" else True


def run() -> None:
    if context.is_offline_mode():
        raise SystemExit("Offline mode is not supported: set DATABASE_URL and run online.")
    engine = create_engine(
        migration_url(),
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_S},
    )
    with engine.connect() as connection:
        connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        connection.commit()
        context.configure(
            connection=connection,
            target_metadata=Base.metadata,
            version_table_schema=SCHEMA,
            include_schemas=True,
            include_name=include_name,
        )
        with context.begin_transaction():
            context.run_migrations()


run()
