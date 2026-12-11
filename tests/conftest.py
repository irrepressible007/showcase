import os
from datetime import timedelta
from decimal import Decimal

import pytest

from nexopay_core import create_app
from nexopay_core.db import Base
from nexopay_core.models import Event, TicketType, utcnow
from tests.helpers import SECRET, SITE_URL

# SQLite runs one write transaction at a time, so on SQLite the concurrency tests
# only show the code is correct when serialized. Point TEST_POSTGRES_URL at a
# Postgres database to race the transactions for real (CI does both).
TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")


@pytest.fixture
def app(tmp_path):
    # A file rather than :memory:, so threads get separate connections.
    url = TEST_POSTGRES_URL or f"sqlite:///{tmp_path / 'test.db'}"
    app = create_app(
        {
            "SECRET_KEY": SECRET,
            "DATABASE_URL": url,
            "SITE_URL": SITE_URL,
            "ALLOW_MOCK_PAYMENTS": True,
            "PAYMENT_PROVIDERS": {},
            "TESTING": True,
        }
    )
    engine = app.extensions["nexopay.engine"]
    Base.metadata.drop_all(engine)  # a shared Postgres database starts clean for every test
    Base.metadata.create_all(engine)
    yield app
    engine.dispose()


@pytest.fixture
def session_factory(app):
    return app.extensions["nexopay.sessionmaker"]


@pytest.fixture
def session(session_factory):
    with session_factory() as session:
        yield session


@pytest.fixture
def event(session):
    """A festival with a one-per-person tier, a buy-several tier and a free tier."""
    festival = Event(
        slug="fest",
        title="Robotics Fest",
        venue="Dhaka",
        starts_at=utcnow() + timedelta(days=7),
        ticket_types=[
            TicketType(name="Entry", price=Decimal("500"), stock=3),
            TicketType(name="Group", price=Decimal("200"), stock=10, allow_quantity=True),
            TicketType(name="Volunteer", price=Decimal("0"), stock=5),
        ],
    )
    session.add(festival)
    session.commit()
    return festival
