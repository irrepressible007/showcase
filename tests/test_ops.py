"""Running it: database URLs from hosting providers, the health check and the job runner."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from nexopay_core.config import database_url
from nexopay_core.models import Order, OrderStatus
from tests.helpers import checkout, release


@pytest.mark.parametrize(
    ("given", "used"),
    [
        ("postgres://u:p@host:5432/db", "postgresql+psycopg://u:p@host:5432/db"),
        ("postgresql://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
        ("postgresql+psycopg://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
        ("sqlite:///local.db", "sqlite:///local.db"),
    ],
)
def test_database_urls_from_hosting_providers_get_a_driver(given, used):
    assert database_url(given) == used


def test_the_health_check_reaches_the_database(app):
    response = app.test_client().get("/healthz")

    assert (response.status_code, response.text) == (200, "ok")


def test_run_jobs_does_a_round_of_every_cron_job(app, session, event):
    order = checkout(session, event, {"Entry": 1}, now=event.starts_at - timedelta(days=30))  # long expired
    order_id = order.id
    release(session)

    with app.app_context():
        result = app.test_cli_runner().invoke(args=["run-jobs", "--once"])

    assert result.exit_code == 0, result.output
    assert "expire-holds: released: 1" in result.output
    with app.extensions["nexopay.sessionmaker"]() as s:
        assert s.scalars(select(Order.status).where(Order.id == order_id)).one() == OrderStatus.EXPIRED
