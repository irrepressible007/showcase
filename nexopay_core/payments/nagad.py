"""
Nagad Online Payment API (checkout, v-0.2.0).

Every request carries `sensitiveData` encrypted with Nagad's RSA public key and
a SHA256withRSA signature made with our private key; Nagad encrypts its replies
to our public key. initialize -> complete (redirect URL) -> the buyer pays in
Nagad -> callback with payment_ref_id -> verify server-side.
"""
import base64
import json
import secrets
from datetime import datetime
from functools import cached_property

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from ..models import DHAKA, AttemptStatus
from .base import CallbackRef, Outcome, Params, PaymentProvider, Redirect
from .http import PaymentError

SANDBOX = "http://sandbox.mynagad.com:10080/remote-payment-gateway-1.0/api/dfs"
LIVE = "https://api.mynagad.com/api/dfs"
FAILED_STATES = {"Aborted", "Cancelled", "Failed", "InvalidRequest", "Fraud"}


def pem(raw: str, kind: str) -> bytes:
    """Nagad hands out bare base64 keys; accept those as well as full PEM."""
    raw = raw.strip()
    if raw.startswith("-----BEGIN"):
        return raw.encode()
    body = "\n".join(raw[i : i + 64] for i in range(0, len(raw), 64))
    return f"-----BEGIN {kind}-----\n{body}\n-----END {kind}-----\n".encode()


class NagadProvider(PaymentProvider):
    code = "nagad"
    label = "Nagad"
    REQUIRED = ("merchant_id", "merchant_number", "public_key", "private_key")
    OPTIONAL = ("base_url",)

    @property
    def base(self) -> str:
        return self.settings.get("base_url") or (SANDBOX if self.sandbox else LIVE)

    @cached_property
    def _nagad_key(self):
        return serialization.load_pem_public_key(pem(self.settings["public_key"], "PUBLIC KEY"))

    @cached_property
    def _our_key(self):
        return serialization.load_pem_private_key(pem(self.settings["private_key"], "PRIVATE KEY"), password=None)

    def _seal(self, payload: dict) -> dict:
        """Encrypt for Nagad and sign as us: the envelope every Nagad request uses."""
        data = json.dumps(payload, separators=(",", ":")).encode()
        return {
            "sensitiveData": base64.b64encode(self._nagad_key.encrypt(data, padding.PKCS1v15())).decode(),
            "signature": base64.b64encode(self._our_key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode(),
        }

    def _open(self, sealed: str) -> dict:
        try:
            return json.loads(self._our_key.decrypt(base64.b64decode(sealed), padding.PKCS1v15()))
        except ValueError as exc:
            raise PaymentError("Nagad: could not decrypt the reply (check the configured keys)") from exc

    @staticmethod
    def _headers(client_ip: str = "") -> dict:
        return {
            "X-KM-Api-Version": "v-0.2.0",
            "X-KM-IP-V4": client_ip or "127.0.0.1",
            "X-KM-Client-Type": "PC_WEB",
            "Content-Type": "application/json",
        }

    @staticmethod
    def order_id(attempt) -> str:
        return attempt.tran_id.replace("-", "")  # Nagad order ids must be alphanumeric

    def initiate(self, attempt, order, *, client_ip=""):
        merchant_id, order_id = self.settings["merchant_id"], self.order_id(attempt)
        now = datetime.now(DHAKA).strftime("%Y%m%d%H%M%S")
        challenge = secrets.token_hex(20)
        init = self._call(
            "POST",
            f"{self.base}/check-out/initialize/{merchant_id}/{order_id}?locale=EN",
            headers=self._headers(client_ip),
            json={
                "accountNumber": self.settings["merchant_number"],
                "dateTime": now,
                **self._seal(
                    {"merchantId": merchant_id, "datetime": now, "orderId": order_id, "challenge": challenge}
                ),
            },
        )
        if "sensitiveData" not in init:
            raise PaymentError(f"Nagad initialize failed: {init.get('message') or init.get('reason')}")
        session = self._open(init["sensitiveData"])
        payment_ref = session.get("paymentReferenceId")
        if not payment_ref or "challenge" not in session:
            raise PaymentError("Nagad initialize returned no payment reference")

        complete = self._call(
            "POST",
            f"{self.base}/check-out/complete/{payment_ref}",
            headers=self._headers(client_ip),
            json={
                **self._seal(
                    {
                        "merchantId": merchant_id,
                        "orderId": order_id,
                        "currencyCode": "050",  # BDT
                        "amount": f"{attempt.amount:.2f}",
                        "challenge": session["challenge"],
                    }
                ),
                "merchantCallbackURL": self.return_url(),
                "additionalMerchantInfo": {"orderReference": order.reference},
            },
        )
        if complete.get("status") != "Success" or not complete.get("callBackUrl"):
            raise PaymentError(f"Nagad complete failed: {complete.get('message')}")
        return Redirect(url=complete["callBackUrl"], provider_ref=payment_ref, payload=complete)

    def callback_ref(self, params: Params) -> CallbackRef:
        return CallbackRef(provider_ref=params.get("payment_ref_id", ""))

    def confirm(self, attempt, params):
        outcome = self._outcome(attempt, self._lookup(attempt.provider_ref))
        if outcome.status == AttemptStatus.INITIATED and params.get("status") == "Aborted":
            return Outcome.cancelled(outcome.payload)
        return outcome

    def verify(self, attempt):
        if not attempt.provider_ref:
            return Outcome.cancelled({"reason": "never created at Nagad"})
        return self._outcome(attempt, self._lookup(attempt.provider_ref))

    def _lookup(self, payment_ref: str) -> dict:
        return self._call("GET", f"{self.base}/verify/payment/{payment_ref}", headers=self._headers())

    def _outcome(self, attempt, data: dict) -> Outcome:
        txn_id = data.get("issuerPaymentRefNo") or data.get("paymentRefId")
        if (
            data.get("status") == "Success"
            and data.get("orderId") == self.order_id(attempt)
            and self.same_amount(data.get("amount"), attempt)
            and txn_id
        ):
            return Outcome.succeeded(txn_id, data)
        if data.get("status") in FAILED_STATES or data.get("status") == "Success":
            return Outcome.failed(data)  # failed, or "success" for a different order or amount
        return Outcome.pending(data)
