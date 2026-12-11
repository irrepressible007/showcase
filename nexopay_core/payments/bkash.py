"""
bKash Tokenized Checkout (v1.2.0-beta).

grant token -> create payment (bkashURL) -> the buyer approves in bKash ->
bKash redirects back with ?paymentID=...&status=... -> we *execute* the payment
server-side. Only an executed payment whose invoice and amount match counts.
"""
from .base import CallbackRef, Outcome, Params, PaymentProvider, Redirect
from .http import PaymentError, TokenCache

SANDBOX = "https://tokenized.sandbox.bka.sh/v1.2.0-beta"
LIVE = "https://tokenized.pay.bka.sh/v1.2.0-beta"
FAILED_STATES = {"Failed", "Cancelled", "Expired"}


class BkashProvider(PaymentProvider):
    code = "bkash"
    label = "bKash"
    REQUIRED = ("app_key", "app_secret", "username", "password")
    OPTIONAL = ("base_url",)
    tokens = TokenCache()

    @property
    def base(self) -> str:
        return self.settings.get("base_url") or (SANDBOX if self.sandbox else LIVE)

    def _token(self) -> str:
        def grant() -> tuple[str, int]:
            data = self._call(
                "POST",
                f"{self.base}/tokenized/checkout/token/grant",
                headers={
                    "username": self.settings["username"],
                    "password": self.settings["password"],
                    "Accept": "application/json",
                },
                json={"app_key": self.settings["app_key"], "app_secret": self.settings["app_secret"]},
            )
            if not data.get("id_token"):
                raise PaymentError(f"bKash token grant failed: {data.get('statusMessage') or data.get('msg')}")
            return data["id_token"], max(int(data.get("expires_in", 3600)) - 300, 60)

        return self.tokens.get_or_fetch(f"{self.base}|{self.settings['app_key']}", grant)

    def _post(self, path: str, body: dict) -> dict:
        return self._call(
            "POST",
            f"{self.base}{path}",
            headers={
                "Authorization": self._token(),
                "X-APP-Key": self.settings["app_key"],
                "Accept": "application/json",
            },
            json=body,
        )

    def initiate(self, attempt, order, *, client_ip=""):
        data = self._post(
            "/tokenized/checkout/create",
            {
                "mode": "0011",
                "payerReference": order.buyer_phone.removeprefix("+88"),
                "callbackURL": self.return_url(),  # bKash appends ?paymentID=...&status=... itself
                "amount": f"{attempt.amount:.2f}",
                "currency": "BDT",
                "intent": "sale",
                "merchantInvoiceNumber": attempt.tran_id,
            },
        )
        if data.get("statusCode") != "0000" or not data.get("bkashURL") or not data.get("paymentID"):
            raise PaymentError(f"bKash create failed: {data.get('statusMessage')}")
        return Redirect(url=data["bkashURL"], provider_ref=data["paymentID"], payload=data)

    def callback_ref(self, params: Params) -> CallbackRef:
        return CallbackRef(provider_ref=params.get("paymentID", ""))

    def confirm(self, attempt, params):
        status = params.get("status")
        if status == "cancel":
            return Outcome.cancelled(params)
        if status != "success":
            return Outcome.failed(params)
        executed = self._post("/tokenized/checkout/execute", {"paymentID": attempt.provider_ref})
        if self._completed(attempt, executed):
            return Outcome.succeeded(executed["trxID"], executed)
        # Execute can time out or report an error after bKash completed the payment: ask once more.
        return self._outcome(attempt, self._query(attempt))

    def verify(self, attempt):
        if not attempt.provider_ref:
            return Outcome.cancelled({"reason": "never created at bKash"})
        data = self._query(attempt)
        if data.get("transactionStatus") == "Initiated":
            # The buyer may have approved and then closed the tab before the redirect: execute now.
            data = self._post("/tokenized/checkout/execute", {"paymentID": attempt.provider_ref})
        return self._outcome(attempt, data)

    def _query(self, attempt) -> dict:
        return self._post("/tokenized/checkout/payment/status", {"paymentID": attempt.provider_ref})

    def _outcome(self, attempt, data: dict) -> Outcome:
        if self._completed(attempt, data):
            return Outcome.succeeded(data["trxID"], data)
        if data.get("transactionStatus") in FAILED_STATES or data.get("transactionStatus") == "Completed":
            return Outcome.failed(data)  # failed, or "completed" for a different invoice or amount
        return Outcome.pending(data)

    def _completed(self, attempt, data: dict) -> bool:
        return (
            data.get("transactionStatus") == "Completed"
            and bool(data.get("trxID"))
            and data.get("merchantInvoiceNumber", attempt.tran_id) == attempt.tran_id
            and self.same_amount(data.get("amount"), attempt)
        )
