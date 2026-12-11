from datetime import timedelta
from decimal import Decimal

import pytest

from nexopay_core.checkout import Buyer, CheckoutError, available_stock, expire_holds, normalize_phone, start_checkout
from nexopay_core.models import Event, OrderStatus, TicketType, utcnow
from tests.helpers import buyer, checkout, release, run_concurrently, tier


def stock(session, event, name):
    t = tier(event, name)
    session.refresh(t)
    return {"held": t.held, "sold": t.sold, "remaining": t.remaining}


def test_checkout_holds_stock_and_prices_the_order(session, event):
    order = checkout(session, event, {"Entry": 1, "Group": 3})

    assert order.status == OrderStatus.PENDING
    assert order.total == Decimal("1100.00")
    assert stock(session, event, "Entry") == {"held": 1, "sold": 0, "remaining": 2}
    assert stock(session, event, "Group")["held"] == 3


@pytest.mark.parametrize("raw", ["01712345678", "+8801712345678", "+880 1712-345678", "8801712345678"])
def test_phone_numbers_are_normalized(raw):
    assert normalize_phone(raw) == "+8801712345678"


def test_one_per_person_tier_rejects_the_same_email_with_another_phone(session, event):
    checkout(session, event, {"Entry": 1})

    with pytest.raises(CheckoutError, match="only once"):
        checkout(session, event, {"Entry": 1}, who=Buyer("Someone", "BUYER1@example.com", "01811111111"))


def test_one_per_person_tier_rejects_the_same_phone_written_differently(session, event):
    checkout(session, event, {"Entry": 1})

    with pytest.raises(CheckoutError, match="only once"):
        checkout(session, event, {"Entry": 1}, who=Buyer("Someone", "other@example.com", "+880 1710-000001"))


def test_one_per_person_tier_cannot_be_bought_in_quantity(session, event):
    with pytest.raises(CheckoutError, match="at most 1"):
        checkout(session, event, {"Entry": 2})


def test_allow_quantity_tier_can_be_bought_several_times(session, event):
    checkout(session, event, {"Group": 4})
    checkout(session, event, {"Group": 2})

    assert stock(session, event, "Group")["held"] == 6


def test_sold_out_and_low_stock_messages(session, event):
    checkout(session, event, {"Group": 8}, who=buyer(1))

    with pytest.raises(CheckoutError, match="Only 2 left"):
        checkout(session, event, {"Group": 5}, who=buyer(2))
    checkout(session, event, {"Group": 2}, who=buyer(2))
    with pytest.raises(CheckoutError, match="sold out"):
        checkout(session, event, {"Group": 1}, who=buyer(3))


def test_a_failing_line_rolls_back_the_whole_order(session, event):
    checkout(session, event, {"Group": 9}, who=buyer(1))

    with pytest.raises(CheckoutError):
        checkout(session, event, {"Entry": 1, "Group": 5}, who=buyer(2))

    assert stock(session, event, "Entry")["held"] == 0  # the Entry hold was taken first, then undone


def test_tiers_from_another_event_are_refused(session, event):
    with pytest.raises(CheckoutError, match="not available"):
        start_checkout(session, event_id=event.id, quantities={999: 1}, buyer=buyer())


def test_expired_holds_release_stock_and_the_person_can_buy_again(session, event):
    order = checkout(session, event, {"Entry": 1})

    released = expire_holds(session, now=utcnow() + timedelta(minutes=11))

    assert released == 1
    assert order.status == OrderStatus.EXPIRED
    assert stock(session, event, "Entry") == {"held": 0, "sold": 0, "remaining": 3}
    checkout(session, event, {"Entry": 1})  # their claim was released with the hold


def test_holds_that_have_not_expired_are_kept(session, event):
    checkout(session, event, {"Entry": 1})

    assert expire_holds(session, now=utcnow() + timedelta(minutes=5)) == 0
    assert stock(session, event, "Entry")["held"] == 1


def test_checkout_releases_expired_holds_itself_when_cron_has_not(session, event):
    first = [checkout(session, event, {"Entry": 1}, who=buyer(i)) for i in (1, 2, 3)]  # all 3 held
    later = utcnow() + timedelta(minutes=11)

    order = checkout(session, event, {"Entry": 1}, who=buyer(4), now=later)

    assert order.status == OrderStatus.PENDING
    for expired in first:
        session.refresh(expired)
        assert expired.status == OrderStatus.EXPIRED
    assert stock(session, event, "Entry") == {"held": 1, "sold": 0, "remaining": 2}


def test_lazy_expiry_leaves_other_events_to_cron(session, event):
    other = Event(
        slug="other", title="Other", starts_at=utcnow(), ticket_types=[TicketType(name="Entry", price=1, stock=5)]
    )
    session.add(other)
    session.commit()
    elsewhere = start_checkout(session, event_id=other.id, quantities={other.ticket_types[0].id: 1}, buyer=buyer(1))

    checkout(session, event, {"Entry": 1}, who=buyer(2), now=utcnow() + timedelta(minutes=11))

    session.refresh(elsewhere)
    assert elsewhere.status == OrderStatus.PENDING


def test_available_stock_counts_lapsed_holds_as_free(session, event):
    checkout(session, event, {"Entry": 1, "Group": 4})
    entry, group = tier(event, "Entry").id, tier(event, "Group").id

    assert available_stock(session, event.id)[entry] == 2
    assert available_stock(session, event.id, now=utcnow() + timedelta(minutes=11))[entry] == 3
    assert available_stock(session, event.id, now=utcnow() + timedelta(minutes=11))[group] == 10


def test_concurrent_buyers_cannot_oversell_the_last_tickets(session_factory, session, event):
    event_id, entry_id = event.id, tier(event, "Entry").id  # 3 in stock
    release(session)

    def buy(i):
        with session_factory() as s:
            return start_checkout(s, event_id=event_id, quantities={entry_id: 1}, buyer=buyer(i)).reference

    results = run_concurrently(12, buy)

    assert sum(isinstance(r, str) for r in results) == 3
    assert sum(isinstance(r, CheckoutError) for r in results) == 9, results


def test_the_same_person_racing_themselves_gets_one_ticket(session_factory, session, event):
    event_id, entry_id = event.id, tier(event, "Entry").id
    release(session)

    def buy(_):
        with session_factory() as s:
            return start_checkout(s, event_id=event_id, quantities={entry_id: 1}, buyer=buyer(1)).reference

    results = run_concurrently(6, buy)

    assert sum(isinstance(r, str) for r in results) == 1, results
