"""Alembic environment, driven by nexopay_core.schema rather than an alembic.ini."""
from alembic import context
from sqlalchemy import create_engine, pool

from nexopay_core import models  # noqa: F401 - importing the models registers every table
from nexopay_core.db import Base

config = context.config
url = config.attributes["url"]
# Batch mode lets the same migration alter tables on SQLite, which can't ALTER
# most constraints in place; on Postgres it emits ordinary ALTER statements.
options = {"target_metadata": Base.metadata, "render_as_batch": True, "compare_type": True}

if context.is_offline_mode():
    context.configure(url=url, literal_binds=True, **options)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, **options)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
