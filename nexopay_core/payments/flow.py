"""
Payment orchestration: the only code that knows about both gateways and orders.
Web routes and the reconciliation job call these functions; providers report
what happened, fulfilment acts on it.
"""
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import atomic, compare_and_set
from ..fulfilment import new_attempt, record_failure, record_success
from ..models import AttemptStatus, Order, OrderStatus, PaymentAttempt, utcnow
from .base import CallbackRef, Outcome, Params, PaymentProvider
from .http import PaymentError

log = logging.getLogger(__name__)


def start_payment(session: Session, order: Order, provider: PaymentProvider, *, client_ip: str = "") -> str:
    """Open an attempt for `order` and return the gateway URL to send the buyer to."""
    with atomic(session):
        # Still held? Then hold it until pay_by, the full time to pay. One UPDATE,
        # so expire_holds can't release the stock between the check and the change.
        holding = compare_and_set(
            session, Order, order.id,
            where=[Order.status == OrderStatus.PENDING, Order.expires_at > utcnow()],
            values={"expires_at": order.pay_by},
        )
    if not holding:
        raise PaymentError("This order can no longer be paid. Please start again.")
    attempt = new_attempt(session, order, provider.code)
    try:
        redirect = provider.initiate(attempt, order, client_ip=client_ip)
    except PaymentError as exc:
        record_failure(session, attempt.id, AttemptStatus.FAILED, {"initiate": str(exc)})
        raise
    with atomic(session):
        attempt.provider_ref = redirect.provider_ref
        attempt.add_log("initiate", redirect.payload)
    return redirect.url


def handle_callback(session: Session, provider: PaymentProvider, params: Params) -> PaymentAttempt | None:
    """
    A browser return or a server-to-server IPN. Returns the attempt it was about,
    or None if it names no attempt that this provider made.
    """
    attempt = find_attempt(session, provider.code, provider.callback_ref(params))
    if attempt is None:
        return None
    if attempt.status != AttemptStatus.SUCCEEDED:  # a retried IPN or a refreshed page needs no second look
        apply_outcome(session, attempt, provider.confirm(attempt, params))
    return attempt


def apply_outcome(session: Session, attempt: PaymentAttempt, outcome: Outcome) -> None:
    if outcome.status == AttemptStatus.SUCCEEDED:
        record_success(session, attempt.id, outcome.provider_txn_id, outcome.payload)
    elif outcome.status in (AttemptStatus.FAILED, AttemptStatus.CANCELLED):
        record_failure(session, attempt.id, outcome.status, outcome.payload)
    # INITIATED: the gateway hasn't settled it yet; reconciliation will ask again.


def find_attempt(session: Session, provider_code: str, ref: CallbackRef) -> PaymentAttempt | None:
    """The attempt this provider made; never one that belongs to another payment method."""
    query = select(PaymentAttempt).where(PaymentAttempt.provider == provider_code)
    if ref.tran_id:
        query = query.where(PaymentAttempt.tran_id == ref.tran_id)
    elif ref.provider_ref:
        query = query.where(PaymentAttempt.provider_ref == ref.provider_ref)
    else:
        return None
    return session.scalars(query).first()


def reconcile(
    session: Session,
    providers: Mapping[str, PaymentProvider],
    *,
    now: datetime | None = None,
    settle_after: timedelta = timedelta(minutes=3),
    give_up_after: timedelta = timedelta(hours=24),
    limit: int = 100,
) -> dict[str, int]:
    """
    Catch payments whose confirmation never reached us (the tab was closed, the
    callback timed out, the IPN got lost) by asking each gateway directly.
    Run from cron every few minutes.
    """
    now = now or utcnow()
    stats = dict.fromkeys(("checked", "succeeded", "failed", "abandoned"), 0)
    initiated = PaymentAttempt.status == AttemptStatus.INITIATED

    stale = session.scalars(
        select(PaymentAttempt.id).where(initiated, PaymentAttempt.created_at < now - give_up_after).limit(limit)
    ).all()
    for attempt_id in stale:
        record_failure(session, attempt_id, AttemptStatus.CANCELLED, {"reconcile": "abandoned"})
        stats["abandoned"] += 1

    pending = session.scalars(
        select(PaymentAttempt)
        .where(
            initiated,
            PaymentAttempt.created_at < now - settle_after,
            PaymentAttempt.created_at >= now - give_up_after,
            PaymentAttempt.provider.in_(list(providers)),
        )
        .order_by(PaymentAttempt.created_at)
        .limit(limit)
    ).all()
    for attempt in pending:
        stats["checked"] += 1
        try:
            outcome = providers[attempt.provider].verify(attempt)
        except PaymentError as exc:
            log.info("Reconcile %s: %s", attempt.tran_id, exc)
            continue
        apply_outcome(session, attempt, outcome)
        if outcome.status == AttemptStatus.SUCCEEDED:
            stats["succeeded"] += 1
        elif outcome.status in (AttemptStatus.FAILED, AttemptStatus.CANCELLED):
            stats["failed"] += 1
    session.commit()
    return stats
