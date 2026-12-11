import threading
from collections.abc import Callable
from typing import Any

from nexopay_core.checkout import Buyer, start_checkout
from nexopay_core.fulfilment import new_attempt, record_success
from nexopay_core.models import Event, Order, TicketType

SECRET = "test-secret-key"
SITE_URL = "https://tickets.example"


def tier(event: Event, name: str) -> TicketType:
    return next(t for t in event.ticket_types if t.name == name)


def buyer(n: int = 1) -> Buyer:
    return Buyer(name=f"Buyer {n}", email=f"buyer{n}@example.com", phone=f"0171{n:07d}")


def checkout(session, event: Event, quantities: dict[str, int], who: Buyer | None = None, **kwargs) -> Order:
    return start_checkout(
        session,
        event_id=event.id,
        quantities={tier(event, name).id: qty for name, qty in quantities.items()},
        buyer=who or buyer(),
        **kwargs,
    )


def pay(session, order: Order, txn_id: str = "TXN-1", provider: str = "bkash") -> Order:
    attempt = new_attempt(session, order, provider)
    return record_success(session, attempt.id, txn_id, {"test": True})


def release(session) -> None:
    """
    End the test's own transaction before other connections write. On SQLite an
    open transaction holds the database's single write lock, so a thread or an
    HTTP request would wait for it until it timed out.
    """
    session.commit()


def run_concurrently(n: int, fn: Callable[[int], Any]) -> list[Any]:
    """Release n threads at the same instant; return what each returned, or the exception it raised."""
    barrier = threading.Barrier(n)
    results: list[Any] = [None] * n

    def worker(i: int) -> None:
        barrier.wait()
        try:
            results[i] = fn(i)
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


class FakeGateway:
    """Stands in for the HTTP client: answers by URL fragment and records every request."""

    def __init__(self, routes: dict[str, Any] | None = None):
        self.routes = dict(routes or {})
        self.calls: list[dict[str, Any]] = []

    def __call__(self, method: str, url: str, *, provider: str, **kwargs: Any) -> dict:
        self.calls.append({"method": method, "url": url, **kwargs})
        for fragment, reply in self.routes.items():
            if fragment in url:
                return reply(kwargs) if callable(reply) else reply
        raise AssertionError(f"unexpected request: {method} {url}")

    def called(self, fragment: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if fragment in call["url"]]
