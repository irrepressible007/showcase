"""
Many buyers, few seats, over real HTTP: does anything oversell?

Point it at a running server that has the mock gateway on (e.g. `docker compose up`)
and at the same database. It adds a one-tier event, sends every buyer through
checkout and the mock gateway at once, then checks the database:

    python scripts/loadtest.py --database-url postgresql+psycopg://postgres:postgres@localhost:5432/nexopay

All buyers come from one address, so start the server with MAX_HELD_PER_CLIENT=0
(the hoarding limit would rightly stop them). Exits non-zero if an invariant broke.
"""
import argparse
import re
import secrets
import statistics
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import requests
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from nexopay_core.config import database_url
from nexopay_core.models import Event, Order, OrderStatus, Ticket, TicketType, utcnow

local = threading.local()


def http() -> requests.Session:
    if not hasattr(local, "session"):
        local.session = requests.Session()
    return local.session


def buy(base: str, slug: str, tier_id: int, n: int, start: threading.Event) -> tuple[str, float]:
    """One buyer: checkout, then pay at the mock gateway. Returns the outcome and the checkout latency."""
    form = {
        "name": f"Load {n}", "email": f"load{n}@example.com", "phone": f"017{n:08d}",
        "method": "mock", f"qty-{tier_id}": "1",
    }
    start.wait()
    began = time.perf_counter()
    response = http().post(f"{base}/events/{slug}/checkout", data=form, allow_redirects=False, timeout=60)
    took = time.perf_counter() - began
    if response.status_code == 422:
        if "your network" in response.text:
            return "hold limit (start the server with MAX_HELD_PER_CLIENT=0)", took
        return "sold out", took
    match = re.search(r"/mock-gateway/([\w-]+)", response.headers.get("Location", ""))
    if response.status_code != 302 or not match:
        return f"checkout HTTP {response.status_code}", took
    paid = http().get(
        f"{base}/payments/mock/return", params={"tran_id": match[1], "outcome": "success"},
        allow_redirects=False, timeout=60,
    )
    return ("ticket" if paid.status_code == 302 else f"payment HTTP {paid.status_code}"), took


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--buyers", type=int, default=500)
    parser.add_argument("--stock", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=100)
    args = parser.parse_args()

    engine = create_engine(database_url(args.database_url))
    slug = f"load-{secrets.token_hex(3)}"
    with Session(engine) as session:
        tier = TicketType(name="Seat", price=Decimal("500"), stock=args.stock)
        session.add(Event(slug=slug, title="Load test", starts_at=utcnow() + timedelta(days=1), ticket_types=[tier]))
        session.commit()
        tier_id = tier.id

    start = threading.Event()
    with ThreadPoolExecutor(args.concurrency) as pool:
        futures = [pool.submit(buy, args.url, slug, tier_id, n, start) for n in range(args.buyers)]
        time.sleep(0.5)  # let the pool's threads line up behind the start signal
        began = time.perf_counter()
        start.set()
        results = [future.result() for future in futures]
        elapsed = time.perf_counter() - began

    outcomes = Counter(outcome for outcome, _ in results)
    latencies = sorted(took for _, took in results)
    with Session(engine) as session:
        tier = session.get(TicketType, tier_id)
        event_id = tier.event_id
        tickets = session.scalar(select(func.count(Ticket.id)).where(Ticket.ticket_type_id == tier_id))
        paid = session.scalar(
            select(func.count(Order.id)).where(Order.event_id == event_id, Order.status == OrderStatus.PAID)
        )
        sold, held, stock = tier.sold, tier.held, tier.stock

    print(f"{args.buyers} buyers for {stock} seats, {args.concurrency} at a time, in {elapsed:.1f}s")
    for outcome, count in outcomes.most_common():
        print(f"  {count:5d}  {outcome}")
    print(
        f"checkout latency: median {statistics.median(latencies) * 1000:.0f} ms, "
        f"p95 {latencies[int(len(latencies) * 0.95) - 1] * 1000:.0f} ms, max {latencies[-1] * 1000:.0f} ms"
    )
    print(f"database: sold {sold}, held {held}, tickets {tickets}, paid orders {paid}")

    expected = min(stock, args.buyers)
    checks = {
        "nothing oversold": sold + held <= stock,
        f"every seat sold ({expected})": sold == expected,
        "one ticket per paid order": tickets == paid == sold,
        "no hold left behind": held == 0,
        "every buyer told 'ticket' got one": outcomes["ticket"] == tickets,
    }
    for name, ok in checks.items():
        print(f"  {'ok ' if ok else 'FAIL'} {name}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
