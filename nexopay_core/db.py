"""Database plumbing: engine setup, the unit-of-work helper and compare-and-set updates."""
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import ColumnElement, Engine, MetaData, create_engine, event, update
from sqlalchemy.orm import DeclarativeBase, Session

# Every unnamed constraint and index gets a predictable name, the same on SQLite
# and Postgres, so a migration can refer to it by name on either.
NAMING_CONVENTION = {
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ix": "ix_%(column_0_label)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def make_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)

    engine = create_engine(url, connect_args={"timeout": 30, "check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None  # SQLAlchemy emits BEGIN itself (below)
        dbapi_connection.execute("PRAGMA foreign_keys = ON")

    @event.listens_for(engine, "begin")
    def _on_begin(connection):
        # SQLite allows one writer at a time. Taking the write lock when the
        # transaction starts makes concurrent writers queue (up to `timeout`)
        # instead of failing halfway with "database is locked". Postgres needs
        # none of this.
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


@contextmanager
def atomic(session: Session) -> Iterator[Session]:
    """One unit of work: commit if the block finishes, roll everything back if it raises."""
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise


def compare_and_set(
    session: Session, model: type, pk: Any, *, where: Iterable[ColumnElement[bool]], values: Mapping[str, Any]
) -> bool:
    """
    UPDATE <model> SET <values> WHERE id = <pk> AND <where>, as one statement.

    Returns True only if this call changed the row. The database checks the
    condition and writes in the same step, so when several requests race to make
    one transition (pending -> paid, valid -> redeemed, ...) exactly one wins,
    without holding a lock between a read and a write.
    """
    stmt = (
        update(model)
        .where(model.id == pk, *where)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).rowcount == 1
