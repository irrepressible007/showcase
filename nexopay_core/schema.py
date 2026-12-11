"""
Schema migrations. The migration scripts live in nexopay_core/migrations and
ship inside the package, so a deployed container can migrate its own database
(`flask --app nexopay_core init-db`).
"""
from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS = Path(__file__).with_name("migrations")


def alembic_config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    # Passed as an attribute, not an ini option: ini values treat "%" specially,
    # and database passwords may contain one.
    config.attributes["url"] = url
    return config


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: str, revision: str) -> None:
    command.downgrade(alembic_config(url), revision)


def new_migration(url: str, message: str) -> None:
    """Write a migration for the difference between the models and a database at head."""
    command.revision(alembic_config(url), message=message, autogenerate=True, rev_id=_next_revision_id())


def _next_revision_id() -> str:
    """0001, 0002, ...: migrations read in order, unlike Alembic's random ids."""
    numbers = [int(path.name[:4]) for path in (MIGRATIONS / "versions").glob("[0-9][0-9][0-9][0-9]_*.py")]
    return f"{max(numbers, default=0) + 1:04d}"
