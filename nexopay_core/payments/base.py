"""
The payment abstraction.

Checkout code talks to this interface, never to a gateway's API. A provider is
an adapter: it knows how to start a payment at its gateway and how to find out
what happened, and it reports that as an Outcome. It never changes an order
itself. payments.flow applies every Outcome through the one success contract in
fulfilment.py, so bKash, Nagad and card payments fulfil orders identically.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar
from urllib.parse import urlencode

from ..models import AttemptStatus, Order, PaymentAttempt, Refund, RefundStatus
from .http import HttpCall, call

Params = Mapping[str, str]


@dataclass(frozen=True)
class Outcome:
    """What the gateway says about one attempt."""

    status: AttemptStatus
    provider_txn_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def succeeded(cls, provider_txn_id: str, payload: Mapping[str, Any]) -> "Outcome":
        return cls(AttemptStatus.SUCCEEDED, str(provider_txn_id), dict(payload))

    @classmethod
    def failed(cls, payload: Mapping[str, Any]) -> "Outcome":
        return cls(AttemptStatus.FAILED, payload=dict(payload))

    @classmethod
    def cancelled(cls, payload: Mapping[str, Any]) -> "Outcome":
        return cls(AttemptStatus.CANCELLED, payload=dict(payload))

    @classmethod
    def pending(cls, payload: Mapping[str, Any] | None = None) -> "Outcome":
        """Not settled yet; reconciliation will ask again."""
        return cls(AttemptStatus.INITIATED, payload=dict(payload or {}))


@dataclass(frozen=True)
class RefundResult:
    """What the gateway says about one refund."""

    status: RefundStatus  # REFUNDED, PROCESSING (accepted, not settled), FAILED (refused) or REVIEW
    provider_refund_id: str = ""
    note: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def refunded(cls, provider_refund_id: str, payload: Mapping[str, Any]) -> "RefundResult":
        return cls(RefundStatus.REFUNDED, str(provider_refund_id), payload=dict(payload))

    @classmethod
    def processing(cls, provider_refund_id: str, payload: Mapping[str, Any]) -> "RefundResult":
        return cls(RefundStatus.PROCESSING, str(provider_refund_id or ""), payload=dict(payload))

    @classmethod
    def refused(cls, note: str, payload: Mapping[str, Any]) -> "RefundResult":
        """The gateway turned the request down, so no money moved."""
        return cls(RefundStatus.FAILED, note=note[:300], payload=dict(payload))

    @classmethod
    def unclear(cls, note: str, payload: Mapping[str, Any]) -> "RefundResult":
        """An answer that might mean money moved: a person has to look."""
        return cls(RefundStatus.REVIEW, note=note[:300], payload=dict(payload))


@dataclass(frozen=True)
class Redirect:
    """Where to send the buyer, and the gateway's own id for this payment."""

    url: str
    provider_ref: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallbackRef:
    """How a callback names its attempt: by our tran_id, or by the gateway's payment id."""

    tran_id: str = ""
    provider_ref: str = ""


class PaymentProvider(ABC):
    code: ClassVar[str]
    label: ClassVar[str]
    REQUIRED: ClassVar[tuple[str, ...]] = ()
    OPTIONAL: ClassVar[tuple[str, ...]] = ()

    def __init__(self, settings: Mapping[str, Any], *, site_url: str, http: HttpCall = call):
        missing = [name for name in self.REQUIRED if not settings.get(name)]
        if missing:
            raise ValueError(f"{self.code}: missing settings {', '.join(missing)}")
        self.settings = settings
        self.sandbox = bool(settings.get("sandbox", True))
        self.site_url = site_url.rstrip("/")
        self.http = http

    # The routes in web.py that gateways send buyers and notifications back to.
    def return_url(self, **query: str) -> str:
        url = f"{self.site_url}/payments/{self.code}/return"
        return f"{url}?{urlencode(query)}" if query else url

    def ipn_url(self) -> str:
        return f"{self.site_url}/payments/{self.code}/ipn"

    def _call(self, method: str, url: str, **kwargs: Any) -> dict:
        return self.http(method, url, provider=self.code, **kwargs)

    @staticmethod
    def same_amount(value: Any, record: PaymentAttempt | Refund) -> bool:
        try:
            return Decimal(str(value)) == record.amount
        except InvalidOperation:
            return False

    @abstractmethod
    def initiate(self, attempt: PaymentAttempt, order: Order, *, client_ip: str = "") -> Redirect:
        """Create the payment at the gateway. Raise PaymentError if it refuses."""

    @abstractmethod
    def callback_ref(self, params: Params) -> CallbackRef:
        """Which attempt a return or IPN request is about."""

    @abstractmethod
    def confirm(self, attempt: PaymentAttempt, params: Params) -> Outcome:
        """
        The buyer came back, or the gateway sent an IPN. Anyone can forge callback
        parameters, so report success only after the gateway's own API confirms it.
        """

    @abstractmethod
    def verify(self, attempt: PaymentAttempt) -> Outcome:
        """Ask the gateway for the attempt's current state (used by reconciliation)."""

    # Refunds. A gateway without a refund API leaves supports_refunds off, and its
    # refunds go straight to review, to be paid from the merchant panel.
    supports_refunds: ClassVar[bool] = False

    def refund(self, attempt: PaymentAttempt, refund: Refund) -> RefundResult:
        """
        Ask the gateway to pay refund.amount back on this attempt's transaction.
        Called at most once per refund. Raise PaymentError when the answer is lost:
        then nobody knows whether the gateway acted, and refund_status finds out.
        """
        raise NotImplementedError

    def refund_status(self, attempt: PaymentAttempt, refund: Refund) -> RefundResult | None:
        """What became of a refund already requested, or None if the gateway can't be asked."""
        return None
