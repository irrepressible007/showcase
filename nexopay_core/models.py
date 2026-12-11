"""
The data model: events with independent ticket tiers, orders that hold stock
while the buyer pays, one PaymentAttempt per try at a gateway, and one Ticket
per admitted person.
"""
import secrets
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I: codes are read aloud at the gate
DHAKA = timezone(timedelta(hours=6))  # Bangladesh has no daylight saving time
Money = Numeric(12, 2)


def utcnow() -> datetime:
    """Naive UTC. SQLite drops time zones, so every timestamp is stored and compared as naive UTC."""
    return datetime.now(UTC).replace(tzinfo=None)


def random_code(length: int) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    venue: Mapped[str] = mapped_column(String(200), default="")
    starts_at: Mapped[datetime]
    on_sale: Mapped[bool] = mapped_column(default=True)
    # Gate staff type this into the scanner page; without it the redeem endpoint refuses.
    scanner_key: Mapped[str] = mapped_column(String(64), default=lambda: secrets.token_urlsafe(24))

    ticket_types: Mapped[list["TicketType"]] = relationship(back_populates="event", order_by="TicketType.id")


class TicketType(Base):
    """
    One sellable tier. Stock is tracked per tier, so "VIP" can sell out while
    "General" stays open. A concert has one tier; a festival might have an entry
    tier, several "entry + activity" combos and an all-inclusive bundle.
    """

    __tablename__ = "ticket_types"
    __table_args__ = (
        CheckConstraint("sold >= 0 AND held >= 0", name="ck_ticket_types_counts"),
        CheckConstraint("sold + held <= stock", name="ck_ticket_types_no_oversell"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(500), default="")
    price: Mapped[Decimal] = mapped_column(Money)
    stock: Mapped[int]
    sold: Mapped[int] = mapped_column(default=0)
    held: Mapped[int] = mapped_column(default=0)  # reserved by unpaid orders until they pay or expire
    # Off: one per person (by email and by phone). On: several per order, repeat purchases allowed.
    allow_quantity: Mapped[bool] = mapped_column(default=False)

    event: Mapped[Event] = relationship(back_populates="ticket_types")

    @property
    def remaining(self) -> int:
        return max(self.stock - self.sold - self.held, 0)

    def max_per_order(self, order_limit: int) -> int:
        return order_limit if self.allow_quantity else 1


class OrderStatus(StrEnum):
    PENDING = "pending_payment"
    PAID = "paid"
    EXPIRED = "expired"


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        Index("ix_orders_status_expires", "status", "expires_at"),
        Index("ix_orders_event_client", "event_id", "client_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Random, never sequential: the order page URL is the buyer's key to their tickets.
    reference: Mapped[str] = mapped_column(String(16), unique=True, default=lambda: "NX" + random_code(10))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    buyer_name: Mapped[str] = mapped_column(String(150))
    buyer_email: Mapped[str] = mapped_column(String(254))
    buyer_phone: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default=OrderStatus.PENDING)
    total: Mapped[Decimal] = mapped_column(Money)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    # Stock is held until expires_at. That is soon after checkout, and moves out to
    # pay_by once the buyer starts a payment, never further.
    expires_at: Mapped[datetime]
    pay_by: Mapped[datetime]
    paid_at: Mapped[datetime | None]
    payment_method: Mapped[str] = mapped_column(String(20), default="")
    # An HMAC of the buyer's network address (never the address itself), for the hold limit.
    client_key: Mapped[str] = mapped_column(String(64), default="")

    event: Mapped[Event] = relationship()
    items: Mapped[list["OrderItem"]] = relationship(back_populates="order", order_by="OrderItem.id")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="order", order_by="Ticket.code")
    attempts: Mapped[list["PaymentAttempt"]] = relationship(
        back_populates="order", order_by="PaymentAttempt.id"
    )
    refunds: Mapped[list["Refund"]] = relationship(back_populates="order", order_by="Refund.id")


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    ticket_type_id: Mapped[int] = mapped_column(ForeignKey("ticket_types.id"))
    quantity: Mapped[int]
    unit_price: Mapped[Decimal] = mapped_column(Money)

    order: Mapped[Order] = relationship(back_populates="items")
    ticket_type: Mapped[TicketType] = relationship()


class PurchaseClaim(Base):
    """
    "One person, one ticket of this tier" as a unique index rather than a check
    in code: two simultaneous checkouts by the same person cannot both insert
    their claim. Only tiers without allow_quantity get claims.
    """

    __tablename__ = "purchase_claims"
    __table_args__ = (UniqueConstraint("ticket_type_id", "identity", name="uq_purchase_claims_identity"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_type_id: Mapped[int] = mapped_column(ForeignKey("ticket_types.id"))
    identity: Mapped[str] = mapped_column(String(270))  # "email:someone@example.com" or "phone:+8801712345678"
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))


class GatewayLog:
    """An audit trail of what a gateway sent us, kept with the row it is about."""

    log: Mapped[list[dict]] = mapped_column(JSON, default=list)

    def add_log(self, step: str, data: object) -> None:
        """Append a gateway payload (reassigned, so the JSON column is saved)."""
        entry = {"step": step, "at": utcnow().isoformat(timespec="seconds"), "data": data}
        self.log = [*(self.log or []), entry]


class AttemptStatus(StrEnum):
    INITIATED = "initiated"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PaymentAttempt(GatewayLog, Base):
    """
    One try at paying an order through one gateway. (provider, provider_txn_id)
    is unique, so one gateway transaction can never pay for two attempts.
    """

    __tablename__ = "payment_attempts"
    __table_args__ = (UniqueConstraint("provider", "provider_txn_id", name="uq_payment_attempts_txn"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    provider: Mapped[str] = mapped_column(String(20))
    tran_id: Mapped[str] = mapped_column(String(40), unique=True)  # our id, sent to the gateway
    amount: Mapped[Decimal] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(12), default=AttemptStatus.INITIATED, index=True)
    provider_ref: Mapped[str] = mapped_column(String(128), default="", index=True)  # the gateway's payment id
    provider_txn_id: Mapped[str | None] = mapped_column(String(128))  # the gateway's final transaction id
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    completed_at: Mapped[datetime | None]

    order: Mapped[Order] = relationship(back_populates="attempts")


class RefundStatus(StrEnum):
    DUE = "due"  # recorded, not yet sent to the gateway
    PROCESSING = "processing"  # sent (or maybe sent); waiting for the gateway to settle it
    REFUNDED = "refunded"
    FAILED = "failed"  # the gateway refused; nothing was paid, so retrying is safe
    REVIEW = "review"  # a person must check the gateway's merchant panel before anything else happens


class Refund(GatewayLog, Base):
    """
    Money owed back: a duplicate payment, or one that arrived after its tickets
    were gone. Always the whole amount of one payment attempt (attempt_id is
    unique), and sent to the gateway at most once: see refunds.py.
    """

    __tablename__ = "refunds"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    attempt_id: Mapped[int] = mapped_column(ForeignKey("payment_attempts.id"), unique=True)
    amount: Mapped[Decimal] = mapped_column(Money)
    reason: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(12), default=RefundStatus.DUE, index=True)
    note: Mapped[str] = mapped_column(String(300), default="")  # why it failed or needs review
    provider_refund_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    requested_at: Mapped[datetime | None]  # when it was sent to the gateway
    completed_at: Mapped[datetime | None]

    order: Mapped[Order] = relationship(back_populates="refunds")
    attempt: Mapped[PaymentAttempt] = relationship()


class TicketStatus(StrEnum):
    VALID = "valid"
    REDEEMED = "redeemed"


class Ticket(Base):
    """
    One per admitted person, and the only copy: the QR view, an emailed PDF or a
    shared link are all renderings of this record, never duplicates of it.
    """

    __tablename__ = "tickets"
    __table_args__ = (Index("ix_tickets_event_status", "event_id", "status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    code: Mapped[str] = mapped_column(String(12), unique=True, default=lambda: random_code(10))  # printed under the QR
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    ticket_type_id: Mapped[int] = mapped_column(ForeignKey("ticket_types.id"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    holder_name: Mapped[str] = mapped_column(String(150))
    status: Mapped[str] = mapped_column(String(10), default=TicketStatus.VALID)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    redeemed_at: Mapped[datetime | None]

    order: Mapped[Order] = relationship(back_populates="tickets")
    ticket_type: Mapped[TicketType] = relationship()


class ScanResult(StrEnum):
    OK = "ok"
    ALREADY_REDEEMED = "already_redeemed"
    WRONG_EVENT = "wrong_event"
    INVALID = "invalid"


class ScanLog(Base):
    """Every scan, admitted or not: the organizer's check-in log and an audit trail."""

    __tablename__ = "scan_logs"
    __table_args__ = (Index("ix_scan_logs_event_created", "event_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("tickets.id"))
    result: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
