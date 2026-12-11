"""
Checkout: turn a ticket selection into a pending order that holds stock while
the buyer pays.

Overselling is prevented with a conditional UPDATE instead of read-then-write:

    UPDATE ticket_types SET held = held + :qty
     WHERE id = :id AND stock - sold - held >= :qty

The database checks and writes in one step, so when two buyers race for the
last ticket one UPDATE matches the row and the other matches nothing. A CHECK
constraint (sold + held <= stock) backs this up in the schema.
"""
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import atomic, compare_and_set
from .models import Event, Order, OrderItem, OrderStatus, PurchaseClaim, TicketType, utcnow

BD_MOBILE = re.compile(r"01[3-9]\d{8}")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class CheckoutError(Exception):
    """A reason the checkout could not go ahead, worded for the buyer."""


@dataclass(frozen=True)
class Buyer:
    name: str
    email: str
    phone: str


def normalize_phone(raw: str) -> str:
    """Any usual way of writing a Bangladeshi mobile number -> +8801XXXXXXXXX."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("880"):
        digits = digits[2:]
    if not BD_MOBILE.fullmatch(digits):
        raise CheckoutError("Enter a Bangladeshi mobile number, e.g. 01712-345678.")
    return "+88" + digits


def identities_for(email: str, phone: str) -> list[str]:
    """Every way the buyer can be recognised; the one-per-person rule applies to each."""
    return sorted({f"email:{email.strip().lower()}", f"phone:{normalize_phone(phone)}"})


def claims_for(order: Order, tiers: Iterable[TicketType]) -> list[PurchaseClaim]:
    identities = identities_for(order.buyer_email, order.buyer_phone)
    return [
        PurchaseClaim(ticket_type_id=tier.id, identity=identity, order_id=order.id)
        for tier in tiers
        if not tier.allow_quantity
        for identity in identities
    ]


def reserve_stock(session: Session, ticket_type_id: int, qty: int, *, into: str) -> bool:
    """Add qty to `held` (checkout) or `sold` (a late payment), only if that many are still free."""
    column = {"held": TicketType.held, "sold": TicketType.sold}[into]
    stmt = (
        update(TicketType)
        .where(TicketType.id == ticket_type_id, TicketType.stock - TicketType.sold - TicketType.held >= qty)
        .values({column: column + qty})
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).rowcount == 1


def start_checkout(
    session: Session,
    *,
    event_id: int,
    quantities: Mapping[object, object],
    buyer: Buyer,
    hold_minutes: int = 10,
    hold_before_payment_minutes: int | None = None,
    order_limit: int = 10,
    client_key: str = "",
    max_held_per_client: int = 0,
    now: datetime | None = None,
) -> Order:
    """
    Hold the chosen tickets for an order. Stock is held for hold_before_payment_minutes,
    then for up to hold_minutes in all once the buyer starts paying (see
    payments.flow.start_payment): an order that never reaches a gateway, the usual
    shape of a bot holding seats, gives its tickets back sooner.
    """
    wanted = _clean_quantities(quantities)
    if sum(wanted.values()) > order_limit:
        raise CheckoutError(f"You can buy at most {order_limit} tickets in one order.")
    name, email = buyer.name.strip(), buyer.email.strip().lower()
    if not name:
        raise CheckoutError("Enter the ticket holder's name.")
    if not EMAIL.fullmatch(email):
        raise CheckoutError("Enter a valid email address.")
    phone = normalize_phone(buyer.phone)
    now = now or utcnow()

    # Give back this event's expired holds first, so stock comes back even when
    # the expire-holds cron job is late or not set up at all. Its own transactions.
    expire_holds(session, now=now, event_id=event_id, limit=50)

    with atomic(session):
        event = session.get(Event, event_id)
        if event is None or not event.on_sale:
            raise CheckoutError("Tickets for this event are not on sale.")
        tiers = {
            tier.id: tier
            for tier in session.scalars(
                select(TicketType).where(TicketType.event_id == event.id, TicketType.id.in_(wanted))
            )
        }
        if tiers.keys() != wanted.keys():
            raise CheckoutError("One of the selected tickets is not available.")
        if max_held_per_client and client_key:
            # A rate limit, not an invariant like stock: two requests racing past it
            # overshoot by an order each, which is harmless, so a plain count will do.
            if held_by_client(session, event.id, client_key, now) + sum(wanted.values()) > max_held_per_client:
                raise CheckoutError(
                    "Too many unpaid tickets are being held from your network right now. "
                    "Finish paying for them or wait a few minutes, then try again."
                )

        order = Order(
            event_id=event.id,
            buyer_name=name,
            buyer_email=email,
            buyer_phone=phone,
            status=OrderStatus.PENDING,
            total=Decimal("0"),
            created_at=now,
            expires_at=now + timedelta(minutes=min(hold_before_payment_minutes or hold_minutes, hold_minutes)),
            pay_by=now + timedelta(minutes=hold_minutes),
            client_key=client_key,
        )
        session.add(order)
        session.flush()  # the order id is needed for the claims below

        # Always the same order: concurrent checkouts on Postgres lock ticket rows
        # in the same sequence, so they can never deadlock each other.
        for tier_id in sorted(wanted):
            tier, qty = tiers[tier_id], wanted[tier_id]
            limit = tier.max_per_order(order_limit)
            if qty > limit:
                raise CheckoutError(f"You can buy at most {limit} of “{tier.name}”.")
            if not reserve_stock(session, tier_id, qty, into="held"):
                session.refresh(tier)
                if tier.remaining == 0:
                    raise CheckoutError(f"“{tier.name}” is sold out.")
                raise CheckoutError(f"Only {tier.remaining} left of “{tier.name}”.")
            order.items.append(OrderItem(ticket_type_id=tier_id, quantity=qty, unit_price=tier.price))
            order.total += tier.price * qty

        session.add_all(claims_for(order, tiers.values()))
        try:
            session.flush()
        except IntegrityError:
            raise CheckoutError("You already have this ticket. Each person can buy it only once.") from None
    return order


def expire_holds(
    session: Session, *, now: datetime | None = None, event_id: int | None = None, limit: int | None = None
) -> int:
    """
    Give back the stock held by unpaid orders whose time ran out. Cron runs it
    every minute for every event; checkout runs it for the event it is selling.
    """
    now = now or utcnow()
    query = (
        select(Order.id)
        .where(Order.status == OrderStatus.PENDING, Order.expires_at < now)
        .order_by(Order.expires_at)
        .limit(limit)
    )
    if event_id is not None:
        query = query.where(Order.event_id == event_id)
    due = session.scalars(query).all()
    expired = 0
    for order_id in due:
        with atomic(session):
            # Re-checked in the UPDATE itself: since the query above, a payment may
            # have landed or the hold may have been extended, and then nothing is released.
            if not compare_and_set(
                session, Order, order_id, where=[Order.status == OrderStatus.PENDING, Order.expires_at < now],
                values={"status": OrderStatus.EXPIRED},
            ):
                continue
            items = session.scalars(
                select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.ticket_type_id)
            )
            for item in items:
                session.execute(
                    update(TicketType)
                    .where(TicketType.id == item.ticket_type_id)
                    .values(held=TicketType.held - item.quantity)
                )
            session.execute(delete(PurchaseClaim).where(PurchaseClaim.order_id == order_id))
            expired += 1
    session.commit()
    return expired


def held_by_client(session: Session, event_id: int, client_key: str, now: datetime) -> int:
    """Tickets for this event in unpaid orders from one network that are still on hold."""
    return session.scalar(
        select(func.coalesce(func.sum(OrderItem.quantity), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.event_id == event_id,
            Order.client_key == client_key,
            Order.status == OrderStatus.PENDING,
            Order.expires_at >= now,
        )
    )


def available_stock(session: Session, event_id: int, *, now: datetime | None = None) -> dict[int, int]:
    """
    Tickets left per tier, counting seats held by orders whose time has run out
    as free: the next checkout releases them before it reserves anything.
    """
    now = now or utcnow()
    lapsed = dict(
        session.execute(
            select(OrderItem.ticket_type_id, func.sum(OrderItem.quantity))
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.event_id == event_id, Order.status == OrderStatus.PENDING, Order.expires_at < now)
            .group_by(OrderItem.ticket_type_id)
        ).all()
    )
    tiers = session.scalars(select(TicketType).where(TicketType.event_id == event_id))
    return {tier.id: tier.remaining + int(lapsed.get(tier.id, 0)) for tier in tiers}


def _clean_quantities(quantities: Mapping[object, object]) -> dict[int, int]:
    wanted: dict[int, int] = {}
    for key, value in quantities.items():
        try:
            tier_id, qty = int(key), int(value or 0)
        except (TypeError, ValueError):
            raise CheckoutError("Choose how many tickets you want.") from None
        if qty < 0:
            raise CheckoutError("Choose how many tickets you want.")
        if qty:
            wanted[tier_id] = qty
    if not wanted:
        raise CheckoutError("Choose at least one ticket.")
    return wanted
