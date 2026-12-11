"""
Paying refunds back through the gateways.

fulfilment.py records a Refund when money arrives that can't become tickets;
this module pays it. One rule shapes it: a refund goes to a gateway at most
once. A single compare-and-set (due -> processing) claims it before any request
is sent, so two workers can't both send it. If the gateway's reply is lost,
nobody knows whether it acted, so the refund is looked up later and never sent
again blind. An answer that might mean money moved without our knowing goes to
a person (status "review") instead of being guessed at.

    due --send--> processing --look up--> refunded
     |                |   \\------------> failed  (refused: retry-refund is safe)
     |                \\----------------> review  (a person checks the merchant panel)
     \\-- gateway has no refund API ----> review
"""
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import atomic, compare_and_set
from .models import Refund, RefundStatus, utcnow
from .payments.base import PaymentProvider, RefundResult
from .payments.http import PaymentError

log = logging.getLogger(__name__)

STAT_FOR = {
    RefundStatus.REFUNDED: "refunded",
    RefundStatus.FAILED: "failed",
    RefundStatus.REVIEW: "review",
    RefundStatus.PROCESSING: "waiting",
}


def process_refunds(
    session: Session,
    providers: Mapping[str, PaymentProvider],
    *,
    now: datetime | None = None,
    recheck_after: timedelta = timedelta(minutes=5),
    give_up_after: timedelta = timedelta(days=3),
    limit: int = 50,
) -> dict[str, int]:
    """Send due refunds, then look up ones sent earlier that haven't settled. Run from cron."""
    now = now or utcnow()
    stats = dict.fromkeys(("sent", "refunded", "failed", "review", "waiting"), 0)

    due = session.scalars(
        select(Refund.id).where(Refund.status == RefundStatus.DUE).order_by(Refund.id).limit(limit)
    ).all()
    for refund_id in due:
        _send(session, refund_id, providers, now, stats)

    # Only refunds sent a while ago: a request still in flight must not be looked
    # up and taken for missing (HTTP calls time out long before recheck_after).
    unsettled = session.scalars(
        select(Refund.id)
        .where(Refund.status == RefundStatus.PROCESSING, Refund.requested_at < now - recheck_after)
        .order_by(Refund.requested_at)
        .limit(limit)
    ).all()
    for refund_id in unsettled:
        _look_up(session, refund_id, providers, now, give_up_after, stats)

    session.commit()
    return stats


def _send(session: Session, refund_id: int, providers: Mapping[str, PaymentProvider], now: datetime, stats) -> None:
    refund = session.get(Refund, refund_id)
    attempt = refund.attempt
    if refund.amount == 0:
        _settle(session, refund_id, RefundStatus.DUE, RefundResult.refunded("", {"free": True}), now)
        stats["refunded"] += 1
        return
    provider = providers.get(attempt.provider)
    if provider is None:
        stats["waiting"] += 1  # that gateway isn't configured on this server
        return
    if not provider.supports_refunds:
        note = f"{provider.label} refunds are made from its merchant panel; then run mark-refunded."
        _settle(session, refund_id, RefundStatus.DUE, RefundResult.unclear(note, {}), now)
        stats["review"] += 1
        return

    with atomic(session):
        claimed = compare_and_set(
            session, Refund, refund_id,
            where=[Refund.status == RefundStatus.DUE],
            values={"status": RefundStatus.PROCESSING, "requested_at": now},
        )
    if not claimed:
        return  # another worker sent it

    try:
        result = provider.refund(attempt, refund)
    except PaymentError as exc:
        log.warning("Refund %s: no answer from %s (%s); it will be looked up", refund_id, provider.code, exc)
        note = "No answer to the refund request; it will be looked up, not sent again."
        _settle(session, refund_id, RefundStatus.PROCESSING, RefundResult(RefundStatus.PROCESSING, note=note,
                payload={"error": str(exc)}), now)
        stats["waiting"] += 1
        return
    stats["sent"] += 1
    _settle(session, refund_id, RefundStatus.PROCESSING, result, now)
    stats[STAT_FOR[result.status]] += 1


def _look_up(
    session: Session, refund_id: int, providers: Mapping[str, PaymentProvider], now: datetime,
    give_up_after: timedelta, stats,
) -> None:
    refund = session.get(Refund, refund_id)
    provider = providers.get(refund.attempt.provider)
    if provider is None:
        stats["waiting"] += 1
        return
    try:
        result = provider.refund_status(refund.attempt, refund)
    except PaymentError as exc:
        log.info("Refund %s: lookup failed (%s); next run", refund_id, exc)
        stats["waiting"] += 1
        return
    if result is None:
        result = RefundResult.unclear(
            f"{provider.label} can't look this refund up. Check the merchant panel, then run "
            "retry-refund if no refund was made, or mark-refunded if one was.",
            {},
        )
    elif result.status == RefundStatus.PROCESSING and refund.requested_at < now - give_up_after:
        result = RefundResult.unclear(f"Still not settled {give_up_after.days} days after it was sent.", result.payload)
    _settle(session, refund_id, RefundStatus.PROCESSING, result, now)
    stats[STAT_FOR[result.status]] += 1


def _settle(session: Session, refund_id: int, expected: RefundStatus, result: RefundResult, now: datetime) -> bool:
    """Apply what the gateway said, if the refund is still where we left it."""
    values: dict = {"status": result.status, "note": result.note}
    if result.provider_refund_id:
        values["provider_refund_id"] = result.provider_refund_id
    if result.status == RefundStatus.REFUNDED:
        values["completed_at"] = now
    with atomic(session):
        changed = compare_and_set(session, Refund, refund_id, where=[Refund.status == expected], values=values)
        if changed and result.payload:
            refund = session.get(Refund, refund_id, populate_existing=True)
            refund.add_log(str(result.status), result.payload)
    return changed


# --- for a person, through the CLI -------------------------------------------

def retry_refund(session: Session, refund_id: int) -> bool:
    """
    Send a refund again: one the gateway refused, or one in review that a person
    has checked in the merchant panel and found unpaid.
    """
    with atomic(session):
        return compare_and_set(
            session, Refund, refund_id,
            where=[Refund.status.in_([RefundStatus.FAILED, RefundStatus.REVIEW])],
            values={"status": RefundStatus.DUE, "note": "", "requested_at": None, "provider_refund_id": None},
        )


def mark_refunded(session: Session, refund_id: int, reference: str, *, now: datetime | None = None) -> bool:
    """Record a refund a person paid from the gateway's merchant panel. Not for one still in flight."""
    with atomic(session):
        return compare_and_set(
            session, Refund, refund_id,
            where=[Refund.status.in_([RefundStatus.DUE, RefundStatus.FAILED, RefundStatus.REVIEW])],
            values={
                "status": RefundStatus.REFUNDED,
                "provider_refund_id": reference,
                "completed_at": now or utcnow(),
                "note": "Refunded by hand from the merchant panel.",
            },
        )
