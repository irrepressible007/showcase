from datetime import timedelta

import pytest
from sqlalchemy import func, select

from nexopay_core.checkout import expire_holds
from nexopay_core.fulfilment import fulfil_free_order, new_attempt, record_failure, record_success
from nexopay_core.models import AttemptStatus, OrderStatus, Refund, Ticket, utcnow
from nexopay_core.payments import Outcome
from nexopay_core.payments.flow import reconcile
from tests.helpers import buyer, checkout, pay, release, run_concurrently, tier


@pytest.fixture
def pending(session, event):
    return checkout(session, event, {"Entry": 1, "Group": 2})


def ticket_count(session, order):
    return session.scalar(select(func.count(Ticket.id)).where(Ticket.order_id == order.id))


def test_success_turns_holds_into_sales_and_issues_one_ticket_per_seat(session, event, pending):
    order = pay(session, pending)

    assert order.status == OrderStatus.PAID
    assert order.payment_method == "bkash"
    assert ticket_count(session, order) == 3
    entry, group = tier(event, "Entry"), tier(event, "Group")
    session.refresh(entry), session.refresh(group)
    assert (entry.held, entry.sold, group.held, group.sold) == (0, 1, 0, 2)


def test_recording_the_same_success_twice_changes_nothing(session, event, pending):
    attempt = new_attempt(session, pending, "bkash")

    record_success(session, attempt.id, "TXN-1")
    record_success(session, attempt.id, "TXN-1")  # a retried IPN

    assert ticket_count(session, pending) == 3
    group = tier(event, "Group")
    session.refresh(group)
    assert group.sold == 2


def test_one_gateway_transaction_cannot_pay_for_two_orders(session, event):
    first = checkout(session, event, {"Group": 1}, who=buyer(1))
    second = checkout(session, event, {"Group": 1}, who=buyer(2))
    attempt_a, attempt_b = new_attempt(session, first, "bkash"), new_attempt(session, second, "bkash")

    record_success(session, attempt_a.id, "TXN-SAME")
    record_success(session, attempt_b.id, "TXN-SAME")  # replayed against a different order

    assert first.status == OrderStatus.PAID
    assert second.status == OrderStatus.PENDING
    assert attempt_b.status == AttemptStatus.INITIATED


def test_paying_an_already_paid_order_again_records_a_refund_not_more_tickets(session, pending):
    pay(session, pending, "TXN-1")
    pay(session, pending, "TXN-2")  # the buyer paid twice from two tabs

    assert ticket_count(session, pending) == 3
    refund = session.scalars(select(Refund)).one()
    assert "Duplicate" in refund.reason


def test_a_late_payment_is_honoured_while_stock_remains(session, event, pending):
    expire_holds(session, now=utcnow() + timedelta(hours=1))

    order = pay(session, pending)

    assert order.status == OrderStatus.PAID
    assert ticket_count(session, order) == 3
    entry = tier(event, "Entry")
    session.refresh(entry)
    assert (entry.held, entry.sold) == (0, 1)


def test_a_late_payment_after_a_sell_out_is_refunded(session, event):
    late = checkout(session, event, {"Entry": 1}, who=buyer(1))
    expire_holds(session, now=utcnow() + timedelta(hours=1))
    for n in (2, 3, 4):
        pay(session, checkout(session, event, {"Entry": 1}, who=buyer(n)), txn_id=f"TXN-{n}")

    order = pay(session, late, txn_id="TXN-LATE")

    assert order.status == OrderStatus.EXPIRED
    assert ticket_count(session, order) == 0
    assert "sold out" in session.scalars(select(Refund)).one().reason
    entry = tier(event, "Entry")
    session.refresh(entry)
    assert entry.sold == 3


def test_a_failure_report_never_overrides_a_success(session, pending):
    attempt = new_attempt(session, pending, "bkash")
    record_success(session, attempt.id, "TXN-1")

    record_failure(session, attempt.id, AttemptStatus.FAILED, {"late": "cancel callback"})

    assert attempt.status == AttemptStatus.SUCCEEDED


def test_duplicate_callbacks_arriving_together_issue_tickets_once(session_factory, session, pending):
    attempt_id = new_attempt(session, pending, "bkash").id
    release(session)

    def deliver(_):
        with session_factory() as s:
            record_success(s, attempt_id, "TXN-RACE")

    assert run_concurrently(8, deliver) == [None] * 8
    assert ticket_count(session, pending) == 3


def test_free_orders_go_through_the_same_contract(session, event):
    order = fulfil_free_order(session, checkout(session, event, {"Volunteer": 1}))

    assert order.status == OrderStatus.PAID
    assert order.payment_method == "free"
    assert ticket_count(session, order) == 1


class StubGateway:
    code = "stub"

    def __init__(self, outcome):
        self.outcome = outcome

    def verify(self, attempt):
        return self.outcome


def test_reconciliation_settles_a_payment_whose_callback_never_arrived(session, pending):
    new_attempt(session, pending, "stub")

    stats = reconcile(
        session, {"stub": StubGateway(Outcome.succeeded("TXN-R", {}))}, now=utcnow() + timedelta(minutes=5)
    )

    assert stats["succeeded"] == 1
    assert pending.status == OrderStatus.PAID


def test_reconciliation_leaves_fresh_attempts_alone(session, pending):
    new_attempt(session, pending, "stub")

    stats = reconcile(session, {"stub": StubGateway(Outcome.succeeded("TXN-R", {}))})

    assert stats["checked"] == 0
    assert pending.status == OrderStatus.PENDING


def test_reconciliation_gives_up_on_abandoned_attempts(session, pending):
    attempt = new_attempt(session, pending, "stub")

    stats = reconcile(session, {"stub": StubGateway(Outcome.pending())}, now=utcnow() + timedelta(hours=25))

    assert stats["abandoned"] == 1
    assert attempt.status == AttemptStatus.CANCELLED
