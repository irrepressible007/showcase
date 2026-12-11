from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from nexopay_core import schema
from nexopay_core.db import Base
from tests.conftest import TEST_POSTGRES_URL


def _empty_database(tmp_path) -> str:
    url = TEST_POSTGRES_URL or f"sqlite:///{tmp_path / 'migrations.db'}"
    engine = create_engine(url)
    Base.metadata.drop_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    engine.dispose()
    return url


def test_migrations_build_exactly_the_schema_the_models_describe(tmp_path):
    url = _empty_database(tmp_path)
    schema.upgrade(url)

    engine = create_engine(url)
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        differences = compare_metadata(context, Base.metadata)
    engine.dispose()

    # A model change without a migration shows up here: run `flask new-migration`.
    assert differences == []


def test_migrations_downgrade_cleanly_and_upgrade_again(tmp_path):
    url = _empty_database(tmp_path)
    schema.upgrade(url)
    schema.downgrade(url, "base")

    engine = create_engine(url)
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    engine.dispose()

    schema.upgrade(url)
    engine = create_engine(url)
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))  # leave a shared Postgres database as found
    engine.dispose()
