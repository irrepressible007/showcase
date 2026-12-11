"""A fake gateway for local development and demos. Registered only when ALLOW_MOCK_PAYMENTS is on."""
from urllib.parse import urlencode

from .base import CallbackRef, Outcome, Params, PaymentProvider, Redirect, RefundResult


class MockProvider(PaymentProvider):
    code = "mock"
    label = "Test payment (no money moves)"
    supports_refunds = True

    def return_url(self, **query: str) -> str:
        # Relative, so the browser stays on whichever host it is using.
        url = f"/payments/{self.code}/return"
        return f"{url}?{urlencode(query)}" if query else url

    def initiate(self, attempt, order, *, client_ip=""):
        return Redirect(url=f"/mock-gateway/{attempt.tran_id}", provider_ref=attempt.tran_id)

    def callback_ref(self, params: Params) -> CallbackRef:
        return CallbackRef(tran_id=params.get("tran_id", ""))

    def confirm(self, attempt, params):
        if params.get("outcome") == "success":
            return Outcome.succeeded(f"MOCK-{attempt.tran_id}", {"mock": True})
        return Outcome.cancelled({"mock": True})

    def verify(self, attempt):
        return Outcome.pending()

    def refund(self, attempt, refund):
        return RefundResult.refunded(f"MOCK-R{refund.id}", {"mock": True})

    def refund_status(self, attempt, refund):
        return RefundResult.refunded(refund.provider_refund_id or f"MOCK-R{refund.id}", {"mock": True})
