"""How long stock stays held, and how much one network can hold at once."""
from datetime import timedelta

import pytest
from flask import request
from sqlalchemy import update

import nexopay_core.checkout as checkout_module
from nexopay_core import create_app
from nexopay_core.checkout import CheckoutError, expire_holds
from nexopay_core.models import Order, OrderStatus, utcnow
from nexopay_core.payments import PaymentError
from nexopay_core.payments.flow import start_payment
from nexopay_core.payments.mock import MockProvider
from nexopay_core.web import client_key
from tests.helpers import SECRET, SITE_URL, buyer, checkout, pay, release, tier

MOCK = MockProvider({}, site_url=SITE_URL)


def short_hold(session, event, who=None, **kwargs):
    return checkout(session, event, {"Entry": 1}, who=who, hold_minutes=10, hold_before_payment_minutes=3, **kwargs)


def test_a_hold_is_short_until_the_buyer_starts_paying(session, event):
    order = short_hold(session, event)

    assert order.expires_at == order.created_at + timedelta(minutes=3)
    assert order.pay_by == order.created_at + timedelta(minutes=10)


def test_starting_a_payment_extends_the_hold_to_the_full_window(session, event):
    order = short_hold(session, event)

    start_payment(session, order, MOCK)

    session.refresh(order)
    assert order.expires_at == order.pay_by
    assert expire_holds(session, now=order.created_at + timedelta(minutes=5)) == 0


def test_a_second_payment_attempt_does_not_extend_the_hold_again(session, event):
    order = short_hold(session, event)
    start_payment(session, order, MOCK)
    start_payment(session, order, MOCK)  # the first was cancelled, say

    session.refresh(order)
    assert order.expires_at == order.pay_by  # never past pay_by, however many attempts


def test_an_order_that_never_reaches_a_gateway_gives_its_stock_back_early(session, event):
    order = short_hold(session, event)

    assert expire_holds(session, now=order.created_at + timedelta(minutes=4)) == 1
    assert tier(event, "Entry").held == 0


def test_a_payment_cannot_start_once_the_short_hold_has_lapsed(session, event):
    order = short_hold(session, event)
    expire_holds(session, now=order.created_at + timedelta(minutes=4))

    with pytest.raises(PaymentError, match="no longer be paid"):
        start_payment(session, order, MOCK)


def test_a_lapsed_hold_cannot_be_paid_even_before_anything_releases_it(session, event):
    order = short_hold(session, event, now=utcnow() - timedelta(minutes=4))

    with pytest.raises(PaymentError, match="no longer be paid"):
        start_payment(session, order, MOCK)


def test_expiry_does_not_release_a_hold_extended_after_it_was_found(session, event, monkeypatch):
    order = short_hold(session, event)
    real_compare_and_set = checkout_module.compare_and_set

    def buyer_starts_paying_in_between(s, model, pk, **kwargs):
        # The buyer starts paying after expire_holds found the order but before its UPDATE.
        s.execute(update(Order).where(Order.id == pk).values(expires_at=order.pay_by))
        return real_compare_and_set(s, model, pk, **kwargs)

    monkeypatch.setattr(checkout_module, "compare_and_set", buyer_starts_paying_in_between)

    assert expire_holds(session, now=order.created_at + timedelta(minutes=4)) == 0
    session.refresh(order)
    assert order.status == OrderStatus.PENDING
    assert tier(event, "Entry").held == 1


def test_one_network_cannot_hold_more_than_its_share(session, event):
    group = {"client_key": "net-a", "max_held_per_client": 5}
    checkout(session, event, {"Group": 3}, who=buyer(1), **group)

    with pytest.raises(CheckoutError, match="your network"):
        checkout(session, event, {"Group": 3}, who=buyer(2), **group)
    checkout(session, event, {"Group": 2}, who=buyer(3), **group)  # exactly at the limit
    checkout(session, event, {"Group": 3}, who=buyer(4), client_key="net-b", max_held_per_client=5)


def test_paid_and_expired_orders_do_not_count_against_the_network(session, event):
    limit = {"client_key": "net-a", "max_held_per_client": 4}
    paid = checkout(session, event, {"Group": 4}, who=buyer(1), **limit)
    pay(session, paid)
    checkout(session, event, {"Group": 4}, who=buyer(2), **limit)  # the paid order isn't a hold any more

    later = utcnow() + timedelta(minutes=11)
    checkout(session, event, {"Group": 2}, who=buyer(3), now=later, **limit)  # nor is the lapsed one


def test_the_limit_is_off_without_a_client_key_or_a_limit(session, event):
    checkout(session, event, {"Group": 8}, who=buyer(1), client_key="", max_held_per_client=2)
    checkout(session, event, {"Group": 2}, who=buyer(2), client_key="net-a", max_held_per_client=0)


def test_client_keys_group_ipv6_by_64_and_hide_the_address():
    key = client_key("2001:db8:1:2::10", SECRET)

    assert key == client_key("2001:db8:1:2:ffff::1", SECRET)  # same /64
    assert key != client_key("2001:db8:1:3::10", SECRET)
    assert client_key("::ffff:203.0.113.7", SECRET) == client_key("203.0.113.7", SECRET)
    assert client_key("203.0.113.7", SECRET) != client_key("203.0.113.8", SECRET)
    assert "203.0.113" not in client_key("203.0.113.7", SECRET)
    assert client_key("not an address", SECRET) == client_key(None, SECRET) == ""


@pytest.mark.parametrize(("hops", "expected"), [(0, "10.0.0.1"), (1, "198.51.100.4")])
def test_the_limit_sees_the_buyer_behind_a_trusted_proxy(tmp_path, hops, expected):
    app = create_app({
        "SECRET_KEY": SECRET, "DATABASE_URL": f"sqlite:///{tmp_path / 'p.db'}", "PROXY_HOPS": hops,
        "PAYMENT_PROVIDERS": {},
    })
    app.add_url_rule("/whoami", "whoami", lambda: request.remote_addr or "")

    response = app.test_client().get(
        "/whoami", headers={"X-Forwarded-For": "198.51.100.4"}, environ_base={"REMOTE_ADDR": "10.0.0.1"}
    )

    assert response.text == expected


def test_the_web_checkout_applies_the_network_limit(app, session, event):
    app.config["MAX_HELD_PER_CLIENT"] = 3
    group_id = tier(event, "Group").id
    release(session)
    client = app.test_client()

    def post(n, qty):
        data = {"name": "A", "email": f"b{n}@example.com", "phone": f"0171{n:07d}", f"qty-{group_id}": str(qty)}
        return client.post("/events/fest/checkout", data=data, environ_base={"REMOTE_ADDR": "203.0.113.7"})

    assert post(1, 2).status_code == 302  # no method chosen: on to the order page, still held
    response = post(2, 2)
    assert response.status_code == 422
    assert b"your network" in response.data
