"""
Signed ticket tokens and gate check-in.

A ticket's QR code carries `<ticket id>.<HMAC-SHA256 signature>`. The scanner
only accepts tokens the server signed, so ticket ids cannot be guessed or
forged. `redeem_ticket` is the control that stops a screenshotted or forwarded
QR code from getting two people in.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime

from itsdangerous import BadSignature, Signer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import atomic, compare_and_set
from .models import ScanLog, ScanResult, Ticket, TicketStatus, utcnow

TICKET_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class ScanOutcome:
    result: ScanResult
    ticket: Ticket | None = None

    @property
    def ok(self) -> bool:
        return self.result == ScanResult.OK


def _signer(secret: str) -> Signer:
    return Signer(secret, salt="nexopay.ticket", digest_method=hashlib.sha256)


def ticket_token(ticket: Ticket, secret: str) -> str:
    """The value encoded in the ticket's QR code."""
    return _signer(secret).sign(ticket.id).decode()


def ticket_id_from_token(token: str, secret: str) -> str | None:
    try:
        value = _signer(secret).unsign(token.strip()).decode()
    except BadSignature:
        return None
    return value if TICKET_ID.fullmatch(value) else None


def find_ticket(session: Session, raw: str, secret: str) -> Ticket | None:
    """Accept the signed QR token, or the 10-character code printed under it for when a QR won't scan."""
    raw = (raw or "").strip()
    ticket_id = ticket_id_from_token(raw, secret)
    if ticket_id:
        return session.get(Ticket, ticket_id)
    code = re.sub(r"[\s-]", "", raw).upper()
    if len(code) == 10:
        return session.scalars(select(Ticket).where(Ticket.code == code)).first()
    return None


def redeem_ticket(
    session: Session, *, raw: str, event_id: int, secret: str, now: datetime | None = None
) -> ScanOutcome:
    """
    Check a ticket in. The status change is one conditional UPDATE
    (valid -> redeemed), so two gates scanning the same ticket at the same moment
    cannot both admit it, and scanning it again never changes anything. Every
    scan is logged, admitted or not.
    """
    now = now or utcnow()
    with atomic(session):
        ticket = find_ticket(session, raw, secret)
        if ticket is None:
            result = ScanResult.INVALID
        elif ticket.event_id != event_id:
            result = ScanResult.WRONG_EVENT
        elif compare_and_set(
            session, Ticket, ticket.id,
            where=[Ticket.status == TicketStatus.VALID],
            values={"status": TicketStatus.REDEEMED, "redeemed_at": now},
        ):
            result = ScanResult.OK
        else:
            result = ScanResult.ALREADY_REDEEMED
        session.add(ScanLog(event_id=event_id, ticket_id=ticket.id if ticket else None, result=result, created_at=now))
    return ScanOutcome(result, ticket)


def gate_counts(session: Session, event_id: int) -> dict[str, int]:
    total, checked_in = session.execute(
        select(
            func.count(Ticket.id),
            func.count(Ticket.id).filter(Ticket.status == TicketStatus.REDEEMED),
        ).where(Ticket.event_id == event_id)
    ).one()
    return {"total": total, "checked_in": checked_in}
