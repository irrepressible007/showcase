"""
SSLCommerz (API v4): the card aggregator, so Visa/Mastercard PCI-DSS scope
stays with them rather than with us.

session init -> the buyer pays on GatewayPageURL -> SSLCommerz POSTs the buyer
back to our success/fail/cancel URL and separately POSTs an IPN -> both are
re-checked with the Validation API before anything is trusted.

Refunds are requested by bank_tran_id and settle later; SSLCommerz answers
with a refund_ref_id, the only key its refund lookup accepts.
"""
from collections.abc import Mapping
from datetime import timedelta

from ..models import utcnow
from .base import CallbackRef, Outcome, Params, PaymentProvider, Redirect, RefundResult
from .http import PaymentError

SANDBOX = "https://sandbox.sslcommerz.com"
LIVE = "https://securepay.sslcommerz.com"
VALID = {"VALID", "VALIDATED"}
REFUND_API = "/validator/api/merchantTransIDvalidationAPI.php"


def _redact(data: Mapping) -> dict:
    """Keep store credentials out of the stored audit log."""
    return {k: v for k, v in dict(data).items() if k not in ("store_id", "store_passwd")}


class SSLCommerzProvider(PaymentProvider):
    code = "sslcommerz"
    label = "Card (Visa / Mastercard)"
    REQUIRED = ("store_id", "store_password")
    supports_refunds = True

    @property
    def base(self) -> str:
        return SANDBOX if self.sandbox else LIVE

    @property
    def _auth(self) -> dict:
        return {"store_id": self.settings["store_id"], "store_passwd": self.settings["store_password"]}

    def initiate(self, attempt, order, *, client_ip=""):
        tran_id = attempt.tran_id
        data = self._call(
            "POST",
            f"{self.base}/gwprocess/v4/api.php",
            data={
                **self._auth,
                "total_amount": f"{attempt.amount:.2f}",
                "currency": "BDT",
                "tran_id": tran_id,
                "success_url": self.return_url(outcome="success", tran_id=tran_id),
                "fail_url": self.return_url(outcome="fail", tran_id=tran_id),
                "cancel_url": self.return_url(outcome="cancel", tran_id=tran_id),
                "ipn_url": self.ipn_url(),
                "cus_name": order.buyer_name[:50],
                "cus_email": order.buyer_email,
                "cus_phone": order.buyer_phone,
                "cus_add1": "N/A",
                "cus_city": "Dhaka",
                "cus_country": "Bangladesh",
                "shipping_method": "NO",
                "product_name": order.event.title[:250],
                "product_category": "Event ticket",
                "product_profile": "non-physical-goods",
                "num_of_item": sum(item.quantity for item in order.items),
                "value_a": order.reference,
            },
        )
        if data.get("status") != "SUCCESS" or not data.get("GatewayPageURL"):
            raise PaymentError(f"SSLCommerz init failed: {data.get('failedreason', 'unknown reason')}")
        return Redirect(url=data["GatewayPageURL"], provider_ref=data.get("sessionkey", ""), payload=_redact(data))

    def callback_ref(self, params: Params) -> CallbackRef:
        return CallbackRef(tran_id=params.get("tran_id", ""))

    def confirm(self, attempt, params):
        outcome = params.get("outcome")  # set on our return URLs; absent on IPNs
        if outcome == "cancel":
            return Outcome.cancelled(_redact(params))
        if outcome == "fail":
            return Outcome.failed(_redact(params))
        val_id = params.get("val_id")
        if not val_id:
            return Outcome.pending(_redact(params))
        data = self._call(
            "GET",
            f"{self.base}/validator/api/validationserverAPI.php",
            params={"val_id": val_id, **self._auth, "format": "json"},
        )
        if (
            data.get("status") in VALID
            and data.get("tran_id") == attempt.tran_id
            and self.same_amount(data.get("amount"), attempt)
            and data.get("currency_type", data.get("currency", "BDT")) == "BDT"
        ):
            return Outcome.succeeded(data.get("bank_tran_id") or val_id, _redact(data))
        if data.get("status") in ("FAILED", "INVALID_TRANSACTION") or data.get("status") in VALID:
            return Outcome.failed(_redact(data))  # failed, or valid for a different transaction or amount
        return Outcome.pending(_redact(data))

    def verify(self, attempt):
        data = self._call(
            "GET",
            f"{self.base}/validator/api/merchantTransIDvalidationAPI.php",
            params={"tran_id": attempt.tran_id, **self._auth, "format": "json"},
        )
        for element in data.get("element") or []:
            txn_id = element.get("bank_tran_id") or element.get("val_id")
            if element.get("status") in VALID and self.same_amount(element.get("amount"), attempt) and txn_id:
                return Outcome.succeeded(txn_id, _redact(element))
        if str(data.get("no_of_trans_found")) == "0" and attempt.created_at < utcnow() - timedelta(hours=2):
            return Outcome.cancelled(_redact(data))  # never paid: the buyer walked away
        return Outcome.pending(_redact(data))

    def refund(self, attempt, refund):
        data = self._call(
            "GET",
            f"{self.base}{REFUND_API}",
            params={
                "bank_tran_id": attempt.provider_txn_id,
                "refund_amount": f"{refund.amount:.2f}",
                "refund_remarks": refund.reason[:255],
                "refe_id": f"{attempt.tran_id}-R",
                **self._auth,
                "format": "json",
            },
        )
        reason = data.get("errorReason") or ""
        if data.get("APIConnect") != "DONE":  # the request itself was turned away
            return RefundResult.refused(f"SSLCommerz: {data.get('APIConnect')} {reason}".strip(), _redact(data))
        if data.get("status") == "failed":
            return RefundResult.refused(f"SSLCommerz: {reason or 'refund refused'}", _redact(data))
        if data.get("status") in ("success", "processing"):
            return RefundResult.processing(data.get("refund_ref_id", ""), _redact(data))
        return RefundResult.unclear(f"SSLCommerz: unexpected refund status {data.get('status')!r}", _redact(data))

    def refund_status(self, attempt, refund):
        if not refund.provider_refund_id:
            return None  # SSLCommerz finds a refund only by its own refund_ref_id
        data = self._call(
            "GET",
            f"{self.base}{REFUND_API}",
            params={"refund_ref_id": refund.provider_refund_id, **self._auth, "format": "json"},
        )
        status, reason = data.get("status"), data.get("errorReason") or ""
        if data.get("APIConnect") == "DONE" and status == "refunded":
            return RefundResult.refunded(refund.provider_refund_id, _redact(data))
        if status == "processing":
            return RefundResult.processing(refund.provider_refund_id, _redact(data))
        if status == "cancelled":
            return RefundResult.refused(f"SSLCommerz cancelled the refund: {reason}".strip(), _redact(data))
        return RefundResult.unclear(f"SSLCommerz refund lookup: {status or data.get('APIConnect')} {reason}".strip(),
                                    _redact(data))
