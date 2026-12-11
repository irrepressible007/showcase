"""
The single "payment succeeded" contract.

bKash, Nagad, SSLCommerz, a free order and the reconciliation job all end in
`record_success`. It is safe to call any number of times for the same payment:
gateways retry IPNs, buyers refresh return pages, and reconciliation may find a
payment that a callback already recorded. Only the first call changes anything.
"""
import logging
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .checkout import claims_for, reserve_stock
from .db import atomic, compare_and_set
from .models import (
    AttemptStatus,
    Order,
    OrderItem,
    OrderStatus,
    PaymentAttempt,
    Refund,
    Ticket,
    TicketType,
    random_code,
    utcnow,
)

log = logging.getLogger(__name__)


class _LatePaymentRefused(Exception):
    """A payment arrived for an order that can no longer take it; the message is the refund reason."""


def new_attempt(session: Session, order: Order, provider_code: str) -> PaymentAttempt:
    """Open a payment attempt. Committed before the buyer leaves, so any callback can find it."""
    with atomic(session):
        attempt = PaymentAttempt(
            order_id=order.id,
            provider=provider_code,
            tran_id=f"{order.reference}-{random_code(4)}",
            amount=order.total,
        )
        session.add(attempt)
    return attempt


def record_failure(session: Session, attempt_id: int, status: str, payload: object = None) -> None:
    """A gateway said no. Never overrides an attempt that has already succeeded."""
    with atomic(session):
        changed = compare_and_set(
            session, PaymentAttempt, attempt_id,
            where=[PaymentAttempt.status == AttemptStatus.INITIATED],
            values={"status": status, "completed_at": utcnow()},
        )
        if changed and payload is not None:
            attempt = session.get(PaymentAttempt, attempt_id, populate_existing=True)
            attempt.add_log(str(status), payload)


def record_success(session: Session, attempt_id: int, provider_txn_id: str, payload: object = None) -> Order:
    """Record a verified payment and fulfil its order: holds become sales, tickets are issued."""
    if not provider_txn_id:
        raise ValueError("a successful payment needs the gateway's transaction id")
    now = utcnow()
    with atomic(session):
        try:
            with session.begin_nested():  # a savepoint, so a duplicate txn id doesn't poison the transaction
                won = compare_and_set(
                    session, PaymentAttempt, attempt_id,
                    where=[PaymentAttempt.status != AttemptStatus.SUCCEEDED],
                    values={"status": AttemptStatus.SUCCEEDED, "provider_txn_id": provider_txn_id, "completed_at": now},
                )
        except IntegrityError:
            log.warning("Gateway transaction %s already paid for another attempt; ignored", provider_txn_id)
            won = False

        attempt = session.get(PaymentAttempt, attempt_id, populate_existing=True)
        order = session.get(Order, attempt.order_id, populate_existing=True)
        if not won:
            return order  # already recorded: a retried IPN, a refreshed page or a reconciliation re-run
        if payload is not None:
            attempt.add_log("success", payload)
        _fulfil(session, order, attempt, now)
    return order


def fulfil_free_order(session: Session, order: Order) -> Order:
    """A zero-total order goes through the same contract as a paid one, with no gateway in between."""
    if order.total != 0:
        raise ValueError("only free orders can skip the payment gateway")
    attempt = new_attempt(session, order, "free")
    return record_success(session, attempt.id, attempt.tran_id, {"free": True})


def _fulfil(session: Session, order: Order, attempt: PaymentAttempt, now: datetime) -> None:
    paid = {"status": OrderStatus.PAID, "paid_at": now, "payment_method": attempt.provider}
    items = sorted(order.items, key=lambda item: item.ticket_type_id)

    if compare_and_set(session, Order, order.id, where=[Order.status == OrderStatus.PENDING], values=paid):
        for item in items:
            session.execute(
                update(TicketType)
                .where(TicketType.id == item.ticket_type_id)
                .values(held=TicketType.held - item.quantity, sold=TicketType.sold + item.quantity)
            )
    else:
        try:
            _accept_late_payment(session, order, items, paid)
        except _LatePaymentRefused as refused:
            reason = str(refused)
            log.warning("Refund due on %s (%s): %s", order.reference, attempt.tran_id, reason)
            session.add(Refund(order_id=order.id, attempt_id=attempt.id, amount=attempt.amount, reason=reason))
            return

    session.add_all(
        Ticket(
            order_id=order.id,
            ticket_type_id=item.ticket_type_id,
            event_id=order.event_id,
            holder_name=order.buyer_name,
        )
        for item in items
        for _ in range(item.quantity)
    )
    log.info("Order %s paid via %s", order.reference, attempt.provider)


def _accept_late_payment(session: Session, order: Order, items: list[OrderItem], paid: dict) -> None:
    """
    Money arrived for an order that is no longer pending. If its hold merely
    expired, sell the tickets anyway when stock and the one-per-person rule still
    allow. The savepoint means a refusal leaves no half-taken stock behind.
    """
    try:
        with session.begin_nested():
            if not compare_and_set(session, Order, order.id, where=[Order.status == OrderStatus.EXPIRED], values=paid):
                raise _LatePaymentRefused("Duplicate payment: the order was already paid through another attempt.")
            for item in items:
                if not reserve_stock(session, item.ticket_type_id, item.quantity, into="sold"):
                    raise _LatePaymentRefused("Payment arrived after the hold expired and the tickets had sold out.")
            session.add_all(claims_for(order, [item.ticket_type for item in items]))
            session.flush()
    except IntegrityError:
        raise _LatePaymentRefused(
            "Payment arrived after the hold expired and the buyer already holds this ticket."
        ) from None
