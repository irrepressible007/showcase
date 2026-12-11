"""Gate check-in, including the double-redemption case: one QR code must never admit two people."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from nexopay_core.models import Event, ScanLog, ScanResult, TicketStatus, utcnow
from nexopay_core.tickets import redeem_ticket, ticket_token
from tests.helpers import SECRET, checkout, pay, release, run_concurrently


@pytest.fixture
def ticket(session, event):
    return pay(session, checkout(session, event, {"Entry": 1})).tickets[0]


def scan(session, raw, event):
    return redeem_ticket(session, raw=raw, event_id=event.id, secret=SECRET)


def test_first_scan_admits_and_a_second_scan_of_the_same_qr_is_rejected(session, event, ticket):
    token = ticket_token(ticket, SECRET)

    first = scan(session, token, event)
    first_used_at = first.ticket.redeemed_at
    second = scan(session, token, event)  # a screenshot of the same QR, shown again

    assert first.result == ScanResult.OK
    assert second.result == ScanResult.ALREADY_REDEEMED
    assert second.ticket.redeemed_at == first_used_at  # the second scan changed nothing


def test_forged_and_tampered_tokens_are_invalid(session, event, ticket):
    token = ticket_token(ticket, SECRET)
    other_id = ("0" if ticket.id[0] != "0" else "1") + ticket.id[1:]

    for raw in (
        other_id + token[32:],  # a different id with this ticket's signature
        ticket_token(ticket, "someone-elses-secret"),
        ticket.id,  # the bare id, unsigned
        "",
    ):
        assert scan(session, raw, event).result == ScanResult.INVALID, raw
    assert ticket.status == TicketStatus.VALID


def test_the_printed_code_works_when_the_qr_will_not_scan(session, event, ticket):
    typed = f"{ticket.code[:5]}-{ticket.code[5:]}".lower()

    assert scan(session, typed, event).result == ScanResult.OK


def test_a_ticket_for_another_event_is_refused_and_stays_unused(session, event, ticket):
    other = Event(slug="other", title="Other", starts_at=utcnow() + timedelta(days=1))
    session.add(other)
    session.commit()

    assert scan(session, ticket_token(ticket, SECRET), other).result == ScanResult.WRONG_EVENT
    assert ticket.status == TicketStatus.VALID


def test_two_gates_scanning_the_same_ticket_at_once_admit_one_person(session_factory, session, event, ticket):
    token, event_id = ticket_token(ticket, SECRET), event.id
    release(session)

    def gate(_):
        with session_factory() as s:
            return redeem_ticket(s, raw=token, event_id=event_id, secret=SECRET).result

    results = run_concurrently(10, gate)

    assert results.count(ScanResult.OK) == 1, results
    assert results.count(ScanResult.ALREADY_REDEEMED) == 9


def test_every_scan_is_logged(session, event, ticket):
    token = ticket_token(ticket, SECRET)
    for raw in (token, token, "nonsense"):
        scan(session, raw, event)

    results = session.scalars(select(ScanLog.result).order_by(ScanLog.id)).all()
    assert results == [ScanResult.OK, ScanResult.ALREADY_REDEEMED, ScanResult.INVALID]
