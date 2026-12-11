"""HTTP layer: buyer pages, gateway callbacks, and the gate scanner's JSON endpoint."""
import hmac
import ipaddress
import logging
from datetime import UTC
from decimal import Decimal

import segno
from flask import Blueprint, Flask, abort, current_app, g, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .checkout import Buyer, CheckoutError, available_stock, start_checkout
from .fulfilment import fulfil_free_order
from .models import DHAKA, Event, Order, OrderStatus, ScanResult, utcnow
from .payments import CallbackRef, PaymentError, PaymentProvider
from .payments.flow import find_attempt, handle_callback, start_payment
from .tickets import gate_counts, redeem_ticket, ticket_token

bp = Blueprint("web", __name__)
log = logging.getLogger(__name__)

SCAN_MESSAGES = {
    ScanResult.OK: "Welcome in!",
    ScanResult.ALREADY_REDEEMED: "Already used",
    ScanResult.WRONG_EVENT: "This ticket is for a different event",
    ScanResult.INVALID: "Not a valid ticket",
}


def db() -> Session:
    if "db" not in g:
        g.db = current_app.extensions["nexopay.sessionmaker"]()
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    session = g.pop("db", None)
    if session is not None:
        session.close()


def providers() -> dict[str, PaymentProvider]:
    return current_app.extensions["nexopay.providers"]


def provider_or_404(code: str) -> PaymentProvider:
    return providers().get(code) or abort(404)


def event_or_404(slug: str) -> Event:
    return db().scalars(select(Event).where(Event.slug == slug)).first() or abort(404)


def order_or_404(reference: str) -> Order:
    return db().scalars(select(Order).where(Order.reference == reference)).first() or abort(404)


@bp.get("/healthz")
def healthz():
    """For the host's health check: the app is up and can reach its database."""
    db().execute(text("SELECT 1"))
    return "ok"


# --- buying -----------------------------------------------------------------

@bp.get("/")
def index():
    events = db().scalars(select(Event).where(Event.on_sale.is_(True)).order_by(Event.starts_at)).all()
    return render_template("index.html", events=events)


@bp.get("/events/<slug>")
def event_page(slug: str):
    return render_event(event_or_404(slug))


def render_event(event: Event, *, error: str | None = None, form=None, status: int = 200):
    return render_template(
        "event.html",
        event=event,
        available=available_stock(db(), event.id),
        providers=providers(),
        error=error,
        form=form or {},
        order_limit=current_app.config["MAX_TICKETS_PER_ORDER"],
    ), status


@bp.post("/events/<slug>/checkout")
def checkout(slug: str):
    event = event_or_404(slug)
    form = request.form
    quantities = {key.removeprefix("qty-"): value for key, value in form.items() if key.startswith("qty-")}
    try:
        order = start_checkout(
            db(),
            event_id=event.id,
            quantities=quantities,
            buyer=Buyer(form.get("name", ""), form.get("email", ""), form.get("phone", "")),
            hold_minutes=current_app.config["HOLD_MINUTES"],
            hold_before_payment_minutes=current_app.config["HOLD_BEFORE_PAYMENT_MINUTES"],
            order_limit=current_app.config["MAX_TICKETS_PER_ORDER"],
            client_key=client_key(request.remote_addr, current_app.secret_key),
            max_held_per_client=current_app.config["MAX_HELD_PER_CLIENT"],
        )
    except CheckoutError as exc:
        return render_event(event, error=str(exc), form=form, status=422)
    if order.total == 0:
        fulfil_free_order(db(), order)
        return redirect(url_for(".order_page", reference=order.reference))
    return send_to_gateway(order, providers().get(form.get("method", "")))


def send_to_gateway(order: Order, provider: PaymentProvider | None):
    if provider is None:  # no method chosen yet: the order page asks for one
        return redirect(url_for(".order_page", reference=order.reference))
    try:
        url = start_payment(db(), order, provider, client_ip=request.remote_addr or "")
    except PaymentError as exc:
        log.warning("Could not start %s payment for %s: %s", provider.code, order.reference, exc)
        return redirect(url_for(".order_page", reference=order.reference, notice="gateway-error"))
    return redirect(url)


@bp.get("/orders/<reference>")
def order_page(reference: str):
    order = order_or_404(reference)
    secret = current_app.secret_key
    return render_template(
        "order.html",
        order=order,
        tickets=[(ticket, ticket_token(ticket, secret)) for ticket in order.tickets],
        last_attempt=order.attempts[-1] if order.attempts else None,
        payable=order.status == OrderStatus.PENDING and order.expires_at > utcnow(),
        providers=providers(),
        notice=request.args.get("notice"),
    )


@bp.post("/orders/<reference>/pay")
def pay_order(reference: str):
    order = order_or_404(reference)
    return send_to_gateway(order, providers().get(request.form.get("method", "")) or abort(400))


# --- gateway callbacks ------------------------------------------------------

@bp.route("/payments/<code>/return", methods=["GET", "POST"])
def payment_return(code: str):
    attempt = _handle_callback(provider_or_404(code))
    if attempt is None:
        return render_template(
            "message.html",
            title="We couldn't confirm that payment",
            body="If money left your account, contact support with the time you paid; "
            "we check every payment against the gateway.",
        ), 400
    return redirect(url_for(".order_page", reference=attempt.order.reference))


@bp.post("/payments/<code>/ipn")
def payment_ipn(code: str):
    return ("OK", 200) if _handle_callback(provider_or_404(code)) else ("rejected", 400)


def _handle_callback(provider: PaymentProvider):
    params = {**request.args.to_dict(), **request.form.to_dict()}
    try:
        return handle_callback(db(), provider, params)
    except PaymentError as exc:
        log.warning("%s callback not confirmed: %s", provider.code, exc)
        return None


@bp.get("/mock-gateway/<tran_id>")
def mock_gateway(tran_id: str):
    provider = provider_or_404("mock")
    attempt = find_attempt(db(), "mock", CallbackRef(tran_id=tran_id)) or abort(404)
    return render_template(
        "mock_gateway.html",
        attempt=attempt,
        success_url=provider.return_url(tran_id=tran_id, outcome="success"),
        cancel_url=provider.return_url(tran_id=tran_id, outcome="cancel"),
    )


# --- the gate ---------------------------------------------------------------

@bp.get("/scan/<slug>")
def scanner(slug: str):
    return render_template("scan.html", event=event_or_404(slug))


@bp.post("/api/events/<slug>/redeem")
def redeem(slug: str):
    event = event_or_404(slug)
    key = request.headers.get("X-Scanner-Key", "")
    if not hmac.compare_digest(key.encode(), event.scanner_key.encode()):
        return jsonify(error="Wrong scanner key for this event."), 403
    body = request.get_json(silent=True) or {}
    outcome = redeem_ticket(db(), raw=str(body.get("code", ""))[:200], event_id=event.id, secret=current_app.secret_key)
    payload = {
        "ok": outcome.ok,
        "result": outcome.result,
        "message": SCAN_MESSAGES[outcome.result],
        "counts": gate_counts(db(), event.id),
    }
    ticket = outcome.ticket
    if ticket is not None and outcome.result != ScanResult.WRONG_EVENT:
        payload["ticket"] = {
            "code": ticket.code,
            "type": ticket.ticket_type.name,
            "holder": ticket.holder_name,
            "redeemed_at": dhaka_time(ticket.redeemed_at) if ticket.redeemed_at else None,
        }
    return jsonify(payload)


# --- helpers ----------------------------------------------------------------

def client_key(remote_addr: str | None, secret: str) -> str:
    """
    Who is asking, for the hold limit: an HMAC of the buyer's network, so raw IP
    addresses are never stored. An IPv6 user usually controls a whole /64 and can
    switch addresses within it at will, so the /64 is what counts.
    """
    try:
        ip = ipaddress.ip_address(remote_addr or "")
    except ValueError:
        return ""
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    network = ipaddress.ip_network(f"{ip}/{64 if ip.version == 6 else 32}", strict=False)
    return hmac.new(secret.encode(), str(network).encode(), "sha256").hexdigest()[:32]



def money(value: Decimal) -> str:
    return "Free" if value == 0 else f"৳{value:,.2f}"


def dhaka_time(value) -> str:
    return value.replace(tzinfo=UTC).astimezone(DHAKA).strftime("%a %d %b %Y, %I:%M %p")


def qr_svg(data: str) -> Markup:
    return Markup(segno.make(data, error="m").svg_inline(scale=5, border=2))


def register_filters(app: Flask) -> None:
    app.add_template_filter(money)
    app.add_template_filter(dhaka_time)
    app.add_template_filter(qr_svg)
