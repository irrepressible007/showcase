"""The one way providers talk HTTP: short timeouts, and every failure becomes a PaymentError."""
import logging
import threading
import time
from collections.abc import Callable

import requests

log = logging.getLogger(__name__)

HttpCall = Callable[..., dict]
TIMEOUT_SECONDS = 20


class PaymentError(Exception):
    """A gateway could not be reached or refused the request. The buyer can retry or pick another method."""


def call(method: str, url: str, *, provider: str, **kwargs) -> dict:
    """A JSON request to a gateway. Transport errors, 5xx replies and non-JSON bodies raise PaymentError."""
    kwargs.setdefault("timeout", TIMEOUT_SECONDS)
    try:
        response = requests.request(method, url, **kwargs)
    except requests.RequestException as exc:
        log.warning("%s: %s %s failed: %s", provider, method, url, exc)
        raise PaymentError(f"{provider}: could not reach the gateway") from exc
    if response.status_code >= 500:
        raise PaymentError(f"{provider}: gateway error {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        log.warning("%s: non-JSON reply (%s): %.300s", provider, response.status_code, response.text)
        raise PaymentError(f"{provider}: unexpected reply from the gateway") from exc
    if not isinstance(data, dict):
        raise PaymentError(f"{provider}: unexpected reply from the gateway")
    return data


class TokenCache:
    """Access tokens shared by every request in the process (bKash tokens live about an hour)."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def get_or_fetch(self, key: str, fetch: Callable[[], tuple[str, int]]) -> str:
        with self._lock:
            hit = self._items.get(key)
            if hit and hit[1] > time.monotonic():
                return hit[0]
        token, ttl_seconds = fetch()
        with self._lock:
            self._items[key] = (token, time.monotonic() + ttl_seconds)
        return token

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
