"""Setup and cron commands: `flask --app nexopay_core <command>`."""
from datetime import timedelta
from decimal import Decimal

import click
from flask import Flask, current_app
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import schema
from .checkout import expire_holds
from .db import atomic
from .models import Event, TicketType, utcnow
from .payments.flow import reconcile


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


def register_cli(app: Flask) -> None:
    for command in (init_db, new_migration, seed_demo, expire_holds_command, reconcile_command):
        app.cli.add_command(command)
