"""The whole loop through HTTP: event page -> checkout -> gateway -> tickets -> gate."""
import pytest
from sqlalchemy import select

from nexopay_core.models import Ticket
from nexopay_core.tickets import ticket_token
from tests.helpers import SECRET, release


@pytest.fixture
def fest(session, event):
    """Plain values the requests need, read once; then the test lets go of the database."""
    values = {"tiers": {t.name: t.id for t in event.ticket_types}, "scanner_key": event.scanner_key}
    release(session)
    return values


@pytest.fixture
def client(app):
    return app.test_client()


def form(fest, **quantities):
    data = {"name": "Rahim Uddin", "email": "rahim@example.com", "phone": "01712345678", "method": "mock"}
    data.update({f"qty-{fest['tiers'][name]}": str(qty) for name, qty in quantities.items()})
    return data


def test_buyer_journey_from_event_page_to_the_gate(client, session_factory, fest):
    assert b"Robotics Fest" in client.get("/events/fest").data

    to_gateway = client.post("/events/fest/checkout", data=form(fest, Entry=1))
    assert to_gateway.status_code == 302 and to_gateway.location.startswith("/mock-gateway/")
    assert client.get(to_gateway.location).status_code == 200

    tran_id = to_gateway.location.rsplit("/", 1)[1]
    back = client.get(f"/payments/mock/return?tran_id={tran_id}&outcome=success")
    order_page = client.get(back.location)
    assert b"<svg" in order_page.data  # the ticket's QR code

    with session_factory() as s:
        token = ticket_token(s.scalars(select(Ticket)).one(), SECRET)
    headers = {"X-Scanner-Key": fest["scanner_key"]}
    first = client.post("/api/events/fest/redeem", json={"code": token}, headers=headers).json
    again = client.post("/api/events/fest/redeem", json={"code": token}, headers=headers).json

    assert first["ok"] and first["counts"] == {"total": 1, "checked_in": 1}
    assert again["result"] == "already_redeemed" and not again["ok"]


def test_a_cancelled_payment_keeps_the_hold_and_offers_another_try(client, fest):
    to_gateway = client.post("/events/fest/checkout", data=form(fest, Entry=1))
    tran_id = to_gateway.location.rsplit("/", 1)[1]

    back = client.get(f"/payments/mock/return?tran_id={tran_id}&outcome=cancel")
    page = client.get(back.location).data

    assert b"didn't go through" in page
    assert b"Complete payment" in page


def test_free_tickets_skip_the_gateway(client, fest):
    response = client.post("/events/fest/checkout", data=form(fest, Volunteer=1))

    assert response.location.startswith("/orders/")
    assert b"<svg" in client.get(response.location).data


def test_checkout_errors_are_shown_on_the_event_page(client, fest):
    response = client.post("/events/fest/checkout", data=form(fest, Entry=2))

    assert response.status_code == 422
    assert "at most 1 of “Entry”".encode() in response.data


def test_the_scanner_endpoint_requires_the_events_key(client, fest):
    for headers in ({}, {"X-Scanner-Key": "guess"}):
        assert client.post("/api/events/fest/redeem", json={"code": "x"}, headers=headers).status_code == 403


def test_callbacks_for_unknown_attempts_are_rejected(client, fest):
    assert client.get("/payments/mock/return?tran_id=nope&outcome=success").status_code == 400
    assert client.post("/payments/mock/ipn", data={"tran_id": "nope"}).status_code == 400
    assert client.get("/payments/bkash/return").status_code == 404  # not configured


def test_the_scanner_fetches_its_fallback_qr_reader_only_with_a_pinned_hash(client, fest):
    page = client.get("/scan/fest").text

    assert "jsqr@1.4.0/dist/jsQR.js" in page  # an exact version, never "latest"
    assert 'integrity: "sha384-' in page
