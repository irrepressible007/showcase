"""Paying refunds back: sent at most once, looked up when the answer is lost, and handed to a person when unclear."""
import threading
import time
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import select

import nexopay_core.refunds as refunds_module
from nexopay_core.db import atomic
from nexopay_core.fulfilment import new_attempt, record_success
from nexopay_core.models import Refund, RefundStatus, utcnow
from nexopay_core.payments import PaymentError
from nexopay_core.payments.bkash import BkashProvider
from nexopay_core.payments.mock import MockProvider
from nexopay_core.payments.nagad import NagadProvider
from nexopay_core.payments.sslcommerz import SSLCommerzProvider
from nexopay_core.refunds import _send, mark_refunded, process_refunds, retry_refund
from tests.conftest import TEST_POSTGRES_URL
from tests.helpers import SITE_URL, FakeGateway, checkout, pay, release, run_concurrently

BKASH = {"app_key": "key", "app_secret": "secret", "username": "user", "password": "pass"}
REFUND = "/payment/refund"
SSL_REFUND = "merchantTransIDvalidationAPI"


def owed(session, event, provider: str) -> Refund:
    """An order paid twice through `provider`: the second payment is owed back."""
    order = checkout(session, event, {"Entry": 1})
    pay(session, order, "TXN-1", provider=provider)
    attempt = new_attempt(session, order, provider)
    with atomic(session):
        attempt.provider_ref = "PAY2"
    record_success(session, attempt.id, "TXN-2", {})
    return session.scalars(select(Refund)).one()


def lost(_kwargs):
    raise PaymentError("bkash: could not reach the gateway")


def bkash_with(routes: dict) -> tuple[BkashProvider, FakeGateway]:
    BkashProvider.tokens.clear()
    gateway = FakeGateway({"token/grant": {"id_token": "tok", "expires_in": 3600}, **routes})
    return BkashProvider(BKASH, site_url=SITE_URL, http=gateway), gateway


def bkash_refund(refund_reply, lookup_reply=None):
    """Our refund request carries an amount; a lookup doesn't. Answer each its own way."""

    def reply(kwargs):
        answer = refund_reply if "amount" in kwargs["json"] else lookup_reply
        return answer(kwargs) if callable(answer) else answer

    return bkash_with({REFUND: reply})


REFUNDED = {"transactionStatus": "Completed", "refundTrxID": "RF1", "originalTrxID": "TXN-2", "amount": "500.00"}


def run(session, provider, minutes=0):
    return process_refunds(session, {provider.code: provider}, now=utcnow() + timedelta(minutes=minutes))


# --- bKash ------------------------------------------------------------------

def test_a_duplicate_payment_is_paid_back_through_its_gateway(session, event):
    refund = owed(session, event, "bkash")
    bkash, gateway = bkash_refund(REFUNDED)

    stats = run(session, bkash)

    session.refresh(refund)
    assert refund.status == RefundStatus.REFUNDED
    assert refund.provider_refund_id == "RF1"
    assert refund.completed_at is not None
    assert refund.log[-1]["data"]["refundTrxID"] == "RF1"
    assert stats["sent"] == stats["refunded"] == 1
    request = gateway.called(REFUND)[0]["json"]
    assert request == {"paymentID": "PAY2", "trxID": "TXN-2", "amount": "500.00", "sku": "ticket",
                       "reason": refund.reason}

    run(session, bkash, minutes=10)
    assert len(gateway.called(REFUND)) == 1  # paid is final


def test_a_lost_refund_reply_is_looked_up_and_never_sent_again(session, event):
    refund = owed(session, event, "bkash")
    bkash, gateway = bkash_refund(lost, REFUNDED)

    run(session, bkash)
    session.refresh(refund)
    assert refund.status == RefundStatus.PROCESSING  # did bKash act? nobody knows yet

    run(session, bkash, minutes=1)
    assert len(gateway.called(REFUND)) == 1  # too soon to look it up

    run(session, bkash, minutes=6)
    session.refresh(refund)
    assert refund.status == RefundStatus.REFUNDED
    sent = [call for call in gateway.called(REFUND) if "amount" in call["json"]]
    assert len(sent) == 1  # one request to pay; the second call was a lookup


def test_a_refused_refund_fails_and_can_safely_be_retried(session, event):
    refund = owed(session, event, "bkash")
    bkash, _ = bkash_refund({"statusCode": "2071", "statusMessage": "Insufficient balance"})

    run(session, bkash)
    session.refresh(refund)
    assert refund.status == RefundStatus.FAILED
    assert refund.note == "bKash: Insufficient balance"

    assert retry_refund(session, refund.id)
    bkash, _ = bkash_refund(REFUNDED)
    run(session, bkash)
    session.refresh(refund)
    assert refund.status == RefundStatus.REFUNDED
    assert refund.note == ""


def test_an_error_from_the_lookup_goes_to_a_person(session, event):
    refund = owed(session, event, "bkash")
    bkash, _ = bkash_refund(lost, {"statusCode": "2001", "statusMessage": "Invalid App Key"})

    run(session, bkash)
    run(session, bkash, minutes=6)

    session.refresh(refund)
    assert refund.status == RefundStatus.REVIEW  # an error proves nothing about whether money moved
    assert "Invalid App Key" in refund.note


def test_a_refund_for_another_amount_goes_to_a_person(session, event):
    refund = owed(session, event, "bkash")
    bkash, _ = bkash_refund({**REFUNDED, "amount": "50.00"})

    run(session, bkash)

    session.refresh(refund)
    assert refund.status == RefundStatus.REVIEW
    assert "50.00" in refund.note


# --- SSLCommerz -------------------------------------------------------------

SSL = {"store_id": "store", "store_password": "pw"}


def sslcommerz_with(reply) -> tuple[SSLCommerzProvider, FakeGateway]:
    gateway = FakeGateway({SSL_REFUND: reply})
    return SSLCommerzProvider(SSL, site_url=SITE_URL, http=gateway), gateway


def ssl_reply(on_request, on_lookup):
    def reply(kwargs):
        answer = on_lookup if "refund_ref_id" in kwargs["params"] else on_request
        return answer(kwargs) if callable(answer) else answer

    return reply


def test_a_card_refund_is_accepted_then_settles_later(session, event):
    refund = owed(session, event, "sslcommerz")
    accepted = {"APIConnect": "DONE", "status": "success", "refund_ref_id": "SRF1", "store_passwd": "pw"}
    settled = {"APIConnect": "DONE", "status": "refunded", "refund_ref_id": "SRF1"}
    sslcommerz, gateway = sslcommerz_with(ssl_reply(accepted, settled))

    run(session, sslcommerz)
    session.refresh(refund)
    assert refund.status == RefundStatus.PROCESSING
    assert refund.provider_refund_id == "SRF1"
    assert "store_passwd" not in refund.log[-1]["data"]  # credentials stay out of the audit log
    request = gateway.calls[0]["params"]
    assert (request["bank_tran_id"], request["refund_amount"]) == ("TXN-2", "500.00")

    run(session, sslcommerz, minutes=6)
    session.refresh(refund)
    assert refund.status == RefundStatus.REFUNDED


def test_a_card_refund_with_no_answer_cannot_be_looked_up_so_goes_to_a_person(session, event):
    refund = owed(session, event, "sslcommerz")
    sslcommerz, gateway = sslcommerz_with(ssl_reply(lost, None))

    run(session, sslcommerz)
    run(session, sslcommerz, minutes=6)

    session.refresh(refund)
    assert refund.status == RefundStatus.REVIEW
    assert "merchant panel" in refund.note
    assert len(gateway.calls) == 1  # never sent twice


def test_a_refund_that_never_settles_goes_to_a_person(session, event):
    refund = owed(session, event, "sslcommerz")
    waiting = {"APIConnect": "DONE", "status": "processing", "refund_ref_id": "SRF1"}
    sslcommerz, _ = sslcommerz_with(ssl_reply({**waiting, "status": "success"}, waiting))

    run(session, sslcommerz)
    run(session, sslcommerz, minutes=60)
    session.refresh(refund)
    assert refund.status == RefundStatus.PROCESSING

    run(session, sslcommerz, minutes=60 * 24 * 4)
    session.refresh(refund)
    assert refund.status == RefundStatus.REVIEW
    assert "not settled" in refund.note


# --- the rest ---------------------------------------------------------------

def test_a_gateway_without_a_refund_api_hands_the_refund_to_a_person(session, event):
    refund = owed(session, event, "nagad")
    nagad = NagadProvider(
        {"merchant_id": "m", "merchant_number": "n", "public_key": "k", "private_key": "k"}, site_url=SITE_URL
    )

    run(session, nagad)
    session.refresh(refund)
    assert refund.status == RefundStatus.REVIEW
    assert "merchant panel" in refund.note

    assert mark_refunded(session, refund.id, "NGD-77")
    session.refresh(refund)
    assert (refund.status, refund.provider_refund_id) == (RefundStatus.REFUNDED, "NGD-77")


def test_a_refund_waits_while_its_gateway_is_not_configured(session, event):
    refund = owed(session, event, "bkash")

    stats = process_refunds(session, {})

    session.refresh(refund)
    assert refund.status == RefundStatus.DUE
    assert stats["waiting"] == 1


def test_nothing_is_sent_for_a_free_refund(session, event):
    order = checkout(session, event, {"Volunteer": 1})
    attempt = new_attempt(session, order, "free")
    session.add(Refund(order_id=order.id, attempt_id=attempt.id, amount=0, reason="test"))
    session.commit()

    process_refunds(session, {})

    assert session.scalars(select(Refund)).one().status == RefundStatus.REFUNDED


def test_operators_cannot_retry_or_close_a_refund_in_flight(session, event):
    refund = owed(session, event, "bkash")
    bkash, _ = bkash_refund(lost)
    run(session, bkash)  # now processing: the request may be at bKash

    assert not retry_refund(session, refund.id)
    assert not mark_refunded(session, refund.id, "X")


class SlowMock(MockProvider):
    """Takes a moment to answer, so racing workers overlap, and counts every refund it is asked for."""

    def __init__(self):
        super().__init__({}, site_url=SITE_URL)
        self.sent = 0
        self.lock = threading.Lock()

    def refund(self, attempt, refund):
        with self.lock:
            self.sent += 1
        time.sleep(0.05)
        return super().refund(attempt, refund)


def test_a_worker_that_found_the_refund_due_too_late_does_not_send_it(session_factory, session, event):
    refund_id = owed(session, event, "mock").id
    release(session)
    mock = SlowMock()

    # Both workers' queries found it due; the second gets to it after the first claimed it.
    for _ in range(2):
        with session_factory() as s:
            _send(s, refund_id, {"mock": mock}, utcnow(), Counter())

    assert mock.sent == 1


@pytest.mark.skipif(not TEST_POSTGRES_URL, reason="SQLite lets one transaction at a time read for writing")
def test_racing_workers_send_a_refund_once(session_factory, session, event, monkeypatch):
    owed(session, event, "mock")
    release(session)
    mock = SlowMock()
    workers = 6
    all_found_it_due = threading.Barrier(workers)
    real_compare_and_set = refunds_module.compare_and_set
    claimed = threading.local()

    def claim_together(*args, **kwargs):
        # Hold every worker at its claim until all have read the refund as due,
        # so the claims really collide instead of running one after another.
        if not getattr(claimed, "tried", False):
            claimed.tried = True
            all_found_it_due.wait(timeout=10)
        return real_compare_and_set(*args, **kwargs)

    monkeypatch.setattr(refunds_module, "compare_and_set", claim_together)

    def worker(_):
        with session_factory() as s:
            return process_refunds(s, {"mock": mock})

    results = run_concurrently(workers, worker)

    assert not [r for r in results if isinstance(r, Exception)], results
    assert mock.sent == 1
    with session_factory() as s:
        assert s.scalars(select(Refund)).one().status == RefundStatus.REFUNDED


def test_the_buyer_sees_the_refund_on_their_order_page(app, session, event):
    refund = owed(session, event, "mock")
    reference = refund.order.reference
    release(session)
    client = app.test_client()

    assert b"is being refunded" in client.get(f"/orders/{reference}").data

    with app.app_context():
        result = app.test_cli_runner().invoke(args=["process-refunds"])
    assert "refunded: 1" in result.output
    assert b"was refunded" in client.get(f"/orders/{reference}").data


def test_the_cli_lists_what_is_owed_and_asks_before_retrying_a_refund_in_review(app, session, event):
    refund = owed(session, event, "nagad")
    refund_id = refund.id
    release(session)
    cli = app.test_cli_runner()

    def run_cli(*args, **kwargs):
        with app.app_context():
            return cli.invoke(args=list(args), **kwargs)

    assert "[due]" in run_cli("refunds").output
    app.extensions["nexopay.providers"]["nagad"] = NagadProvider(
        {"merchant_id": "m", "merchant_number": "n", "public_key": "k", "private_key": "k"}, site_url=SITE_URL
    )
    run_cli("process-refunds")
    assert "[review]" in run_cli("refunds").output

    declined = run_cli("retry-refund", str(refund_id), input="n\n")
    assert declined.exit_code == 1
    assert "[review]" in run_cli("refunds").output
    assert run_cli("retry-refund", str(refund_id), input="y\n").exit_code == 0
    assert "[due]" in run_cli("refunds").output


@pytest.fixture(autouse=True)
def _fresh_bkash_tokens():
    yield
    BkashProvider.tokens.clear()
