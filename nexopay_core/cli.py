"""Setup and cron commands: `flask --app nexopay_core <command>`."""
import logging
import time
from datetime import timedelta
from decimal import Decimal

import click
from flask import Flask, current_app
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import schema
from .checkout import expire_holds
from .db import atomic
from .models import Event, Refund, RefundStatus, TicketType, utcnow
from .payments.flow import reconcile
from .refunds import mark_refunded, process_refunds, retry_refund

log = logging.getLogger(__name__)


def _session() -> Session:
    return current_app.extensions["nexopay.sessionmaker"]()


@click.command("init-db")
def init_db() -> None:
    """Create the tables, or bring an existing database up to date. Safe to run on every deploy."""
    schema.upgrade(current_app.config["DATABASE_URL"])
    click.echo("Database is up to date.")


@click.command("new-migration")
@click.argument("message")
def new_migration(message: str) -> None:
    """Write a migration for model changes (the database must be up to date first)."""
    schema.new_migration(current_app.config["DATABASE_URL"], message)


@click.command("seed-demo")
def seed_demo() -> None:
    """Add a single-tier concert and a multi-tier festival to try the flow with."""
    with _session() as session:
        if session.scalars(select(Event).where(Event.slug == "indie-night")).first():
            click.echo("Demo events already exist.")
            return
        now = utcnow()
        concert = Event(
            slug="indie-night",
            title="Indie Night on the Rooftop",
            venue="Gulshan, Dhaka",
            starts_at=now + timedelta(days=14),
            ticket_types=[TicketType(name="General admission", price=Decimal("800"), stock=200)],
        )
        festival = Event(
            slug="robotics-fest",
            title="Dhaka Youth Robotics Fest",
            venue="ICCB, Dhaka",
            starts_at=now + timedelta(days=30),
            ticket_types=[
                TicketType(name="Entry", description="Exhibition halls", price=Decimal("300"), stock=500),
                TicketType(name="Entry + Drone Race", price=Decimal("700"), stock=60),
                TicketType(name="Entry + Line Follower", price=Decimal("600"), stock=60),
                TicketType(name="All-access bundle", description="Every activity", price=Decimal("1200"), stock=40),
                TicketType(name="School group (per student)", price=Decimal("200"), stock=300, allow_quantity=True),
                TicketType(name="Volunteer pass", price=Decimal("0"), stock=30),
            ],
        )
        with atomic(session):
            session.add_all([concert, festival])
        site = current_app.config["SITE_URL"]
        for event in (concert, festival):
            click.echo(f"{event.title}\n  buy:  {site}/events/{event.slug}")
            click.echo(f"  scan: {site}/scan/{event.slug}   scanner key: {event.scanner_key}")


@click.command("expire-holds")
def expire_holds_command() -> None:
    """Release stock held by unpaid orders whose time ran out (cron: every minute)."""
    with _session() as session:
        click.echo(f"Released {expire_holds(session)} expired order(s).")


@click.command("reconcile")
def reconcile_command() -> None:
    """Ask gateways about payments whose callback never arrived (cron: every few minutes)."""
    with _session() as session:
        stats = reconcile(session, current_app.extensions["nexopay.providers"])
    click.echo(", ".join(f"{key}: {value}" for key, value in stats.items()))


@click.command("process-refunds")
def process_refunds_command() -> None:
    """Pay due refunds through the gateways and settle ones already sent (cron: every 10 minutes)."""
    with _session() as session:
        stats = process_refunds(session, current_app.extensions["nexopay.providers"])
    click.echo(", ".join(f"{key}: {value}" for key, value in stats.items()))


@click.command("refunds")
def list_refunds() -> None:
    """Refunds not paid yet, and what each is waiting for."""
    with _session() as session:
        refunds = session.scalars(
            select(Refund).where(Refund.status != RefundStatus.REFUNDED).order_by(Refund.id)
        ).all()
        if not refunds:
            click.echo("Nothing owed.")
        for refund in refunds:
            click.echo(
                f"#{refund.id}  {refund.order.reference}  {refund.amount} BDT via {refund.attempt.provider}  "
                f"[{refund.status}]  {refund.note or refund.reason}"
            )


@click.command("retry-refund")
@click.argument("refund_id", type=int)
def retry_refund_command(refund_id: int) -> None:
    """Send a failed refund again, or one in review that the merchant panel shows was never paid."""
    with _session() as session:
        refund = session.get(Refund, refund_id)
        if refund is None:
            raise click.ClickException(f"No refund #{refund_id}.")
        if refund.status == RefundStatus.REVIEW:
            click.confirm(
                "This refund is in review: the gateway may already have paid it. Retry only if its merchant "
                "panel shows no refund for this payment. Retry?",
                abort=True,
            )
        if not retry_refund(session, refund_id):
            raise click.ClickException(f"Refund #{refund_id} is {refund.status}; only failed or review can retry.")
    click.echo(f"Refund #{refund_id} will be sent on the next process-refunds run.")


@click.command("mark-refunded")
@click.argument("refund_id", type=int)
@click.option("--reference", required=True, help="The refund's id in the gateway's merchant panel.")
def mark_refunded_command(refund_id: int, reference: str) -> None:
    """Record a refund that was paid by hand from the gateway's merchant panel."""
    with _session() as session:
        if not mark_refunded(session, refund_id, reference):
            raise click.ClickException(f"Refund #{refund_id} doesn't exist, is already paid, or is still in flight.")
    click.echo(f"Refund #{refund_id} marked refunded.")


@click.command("run-jobs")
@click.option("--every", default=60, show_default=True, help="Seconds between rounds.")
@click.option("--once", is_flag=True, help="Run one round and exit.")
def run_jobs(every: int, once: bool) -> None:
    """Run expire-holds, reconcile and process-refunds in a loop, for hosts without cron."""
    providers = current_app.extensions["nexopay.providers"]
    jobs = {
        "expire-holds": lambda session: {"released": expire_holds(session)},
        "reconcile": lambda session: reconcile(session, providers),
        "process-refunds": lambda session: process_refunds(session, providers),
    }
    while True:
        for name, job in jobs.items():
            try:
                with _session() as session:
                    stats = job(session)
            except Exception:  # one failing job must not stop the others, or the next round
                log.exception("%s failed", name)
                continue
            if any(stats.values()):
                click.echo(f"{name}: " + ", ".join(f"{key}: {value}" for key, value in stats.items()))
        if once:
            return
        time.sleep(every)


def register_cli(app: Flask) -> None:
    for command in (
        init_db, new_migration, seed_demo, expire_holds_command, reconcile_command,
        process_refunds_command, list_refunds, retry_refund_command, mark_refunded_command, run_jobs,
    ):
        app.cli.add_command(command)
