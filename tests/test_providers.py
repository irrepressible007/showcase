"""Each gateway adapter against a fake HTTP client: what we send, and what we refuse to believe."""
import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import select

from nexopay_core.models import AttemptStatus, OrderStatus, PaymentAttempt
from nexopay_core.payments.bkash import BkashProvider
from nexopay_core.payments.flow import handle_callback, start_payment
from nexopay_core.payments.mock import MockProvider
from nexopay_core.payments.nagad import NagadProvider
from nexopay_core.payments.sslcommerz import SSLCommerzProvider
from tests.helpers import SITE_URL, FakeGateway, checkout

BKASH = {"app_key": "key", "app_secret": "secret", "username": "user", "password": "pass"}
CREATED = {"statusCode": "0000", "paymentID": "PAY1", "bkashURL": "https://bkash.example/pay/PAY1"}


def started(session, event, provider):
    order = checkout(session, event, {"Entry": 1})
    url = start_payment(session, order, provider)
    attempt = session.scalars(select(PaymentAttempt).where(PaymentAttempt.order_id == order.id)).one()
    return order, attempt, url


# --- bKash ------------------------------------------------------------------

@pytest.fixture
def bkash_gateway():
    BkashProvider.tokens.clear()
    return FakeGateway({"token/grant": {"id_token": "tok", "expires_in": 3600}, "/checkout/create": CREATED})


@pytest.fixture
def bkash(bkash_gateway):
    return BkashProvider(BKASH, site_url=SITE_URL, http=bkash_gateway)


def completed(attempt, **changes):
    return {"transactionStatus": "Completed", "trxID": "BK123", "merchantInvoiceNumber": attempt.tran_id,
            "amount": "500.00", **changes}


def test_bkash_payment_is_created_with_our_invoice_amount_and_callback(session, event, bkash, bkash_gateway):
    _, attempt, url = started(session, event, bkash)

    assert url == "https://bkash.example/pay/PAY1"
    assert attempt.provider_ref == "PAY1"
    create = bkash_gateway.called("/checkout/create")[0]
    assert create["json"]["amount"] == "500.00"
    assert create["json"]["merchantInvoiceNumber"] == attempt.tran_id
    assert create["json"]["callbackURL"] == f"{SITE_URL}/payments/bkash/return"
    assert create["headers"]["Authorization"] == "tok"


def test_bkash_return_executes_the_payment_before_trusting_it(session, event, bkash, bkash_gateway):
    order, attempt, _ = started(session, event, bkash)
    bkash_gateway.routes["/checkout/execute"] = completed(attempt)

    handle_callback(session, bkash, {"paymentID": "PAY1", "status": "success"})

    assert order.status == OrderStatus.PAID
    assert attempt.provider_txn_id == "BK123"


def test_a_forged_success_redirect_does_not_pay_the_order(session, event, bkash, bkash_gateway):
    order, attempt, _ = started(session, event, bkash)
    bkash_gateway.routes["/checkout/execute"] = {"statusCode": "2056", "statusMessage": "Invalid Payment State"}
    bkash_gateway.routes["/payment/status"] = {"transactionStatus": "Initiated"}

    handle_callback(session, bkash, {"paymentID": "PAY1", "status": "success"})

    assert order.status == OrderStatus.PENDING
    assert attempt.status == AttemptStatus.INITIATED  # left for reconciliation


def test_bkash_execute_error_falls_back_to_a_status_query(session, event, bkash, bkash_gateway):
    order, attempt, _ = started(session, event, bkash)
    bkash_gateway.routes["/checkout/execute"] = {"statusCode": "9999", "statusMessage": "System error"}
    bkash_gateway.routes["/payment/status"] = completed(attempt)

    handle_callback(session, bkash, {"paymentID": "PAY1", "status": "success"})

    assert order.status == OrderStatus.PAID


def test_bkash_completed_for_a_different_amount_is_not_a_payment(session, event, bkash, bkash_gateway):
    order, attempt, _ = started(session, event, bkash)
    bkash_gateway.routes["/checkout/execute"] = completed(attempt, amount="5.00")
    bkash_gateway.routes["/payment/status"] = completed(attempt, amount="5.00")

    handle_callback(session, bkash, {"paymentID": "PAY1", "status": "success"})

    assert order.status == OrderStatus.PENDING
    assert attempt.status == AttemptStatus.FAILED


def test_bkash_cancel_needs_no_gateway_call(session, event, bkash, bkash_gateway):
    _, attempt, _ = started(session, event, bkash)
    calls_before = len(bkash_gateway.calls)

    handle_callback(session, bkash, {"paymentID": "PAY1", "status": "cancel"})

    assert attempt.status == AttemptStatus.CANCELLED
    assert len(bkash_gateway.calls) == calls_before


def test_bkash_token_is_granted_once_and_reused(session, event, bkash, bkash_gateway):
    started(session, event, bkash)
    order = checkout(session, event, {"Group": 1})
    start_payment(session, order, bkash)

    assert len(bkash_gateway.called("token/grant")) == 1


def test_a_callback_cannot_settle_another_methods_attempt(session, event, bkash):
    order, attempt, _ = started(session, event, bkash)
    mock = MockProvider({}, site_url=SITE_URL)

    assert handle_callback(session, mock, {"tran_id": attempt.tran_id, "outcome": "success"}) is None
    assert order.status == OrderStatus.PENDING


# --- SSLCommerz -------------------------------------------------------------

@pytest.fixture
def ssl_gateway():
    return FakeGateway({"/gwprocess/v4/api.php": {
        "status": "SUCCESS", "GatewayPageURL": "https://ssl.example/pay", "sessionkey": "S1",
    }})


@pytest.fixture
def sslcommerz(ssl_gateway):
    return SSLCommerzProvider({"store_id": "store", "store_password": "pw"}, site_url=SITE_URL, http=ssl_gateway)


def valid(attempt, **changes):
    return {"status": "VALID", "tran_id": attempt.tran_id, "amount": "500.00", "currency_type": "BDT",
            "bank_tran_id": "BANK1", "store_id": "store", **changes}


def test_card_return_is_validated_with_sslcommerz_before_the_order_is_paid(session, event, sslcommerz, ssl_gateway):
    order, attempt, url = started(session, event, sslcommerz)
    ssl_gateway.routes["validationserverAPI"] = valid(attempt)

    handle_callback(session, sslcommerz, {"outcome": "success", "tran_id": attempt.tran_id, "val_id": "V1"})

    assert url == "https://ssl.example/pay"
    assert order.status == OrderStatus.PAID
    assert ssl_gateway.called("validationserverAPI")[0]["params"]["val_id"] == "V1"
    assert all("store_id" not in entry["data"] for entry in attempt.log)  # credentials stay out of the log


def test_card_validation_for_another_transaction_is_rejected(session, event, sslcommerz, ssl_gateway):
    order, attempt, _ = started(session, event, sslcommerz)
    ssl_gateway.routes["validationserverAPI"] = valid(attempt, tran_id="SOMEONE-ELSES")

    handle_callback(session, sslcommerz, {"outcome": "success", "tran_id": attempt.tran_id, "val_id": "V1"})

    assert order.status == OrderStatus.PENDING


def test_card_ipn_pays_the_order_even_if_the_buyer_never_returns(session, event, sslcommerz, ssl_gateway):
    order, attempt, _ = started(session, event, sslcommerz)
    ssl_gateway.routes["validationserverAPI"] = valid(attempt)

    handle_callback(session, sslcommerz, {"tran_id": attempt.tran_id, "val_id": "V1", "status": "VALID"})

    assert order.status == OrderStatus.PAID


# --- Nagad ------------------------------------------------------------------

def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return key, private_pem, public_pem


def bare(pem_text):
    """The way Nagad hands keys out: base64 only, no BEGIN/END lines."""
    return "".join(line for line in pem_text.splitlines() if not line.startswith("-----"))


def test_nagad_requests_are_encrypted_to_nagad_signed_by_us_and_verified(session, event):
    nagad_key, _, nagad_public = keypair()
    our_key, our_private, _ = keypair()

    def unseal(body):
        plain = nagad_key.decrypt(base64.b64decode(body["sensitiveData"]), padding.PKCS1v15())
        our_key.public_key().verify(base64.b64decode(body["signature"]), plain, padding.PKCS1v15(), hashes.SHA256())
        return json.loads(plain)

    def initialize(request):
        assert unseal(request["json"])["challenge"]
        reply = json.dumps({"paymentReferenceId": "NREF1", "challenge": "nagad-challenge"}).encode()
        return {"sensitiveData": base64.b64encode(our_key.public_key().encrypt(reply, padding.PKCS1v15())).decode()}

    def complete(request):
        sealed = unseal(request["json"])
        assert (sealed["challenge"], sealed["amount"]) == ("nagad-challenge", "500.00")
        return {"status": "Success", "callBackUrl": "https://nagad.example/pay/NREF1"}

    gateway = FakeGateway({"/check-out/initialize/": initialize, "/check-out/complete/NREF1": complete})
    nagad = NagadProvider(
        {"merchant_id": "683002007104225", "merchant_number": "01711111111",
         "public_key": bare(nagad_public), "private_key": our_private},
        site_url=SITE_URL, http=gateway,
    )

    order, attempt, url = started(session, event, nagad)
    gateway.routes["/verify/payment/NREF1"] = {
        "status": "Success", "orderId": attempt.tran_id.replace("-", ""), "amount": "500", "issuerPaymentRefNo": "NG7",
    }
    handle_callback(session, nagad, {"payment_ref_id": "NREF1", "status": "Success"})

    assert url == "https://nagad.example/pay/NREF1"
    assert order.status == OrderStatus.PAID
    assert attempt.provider_txn_id == "NG7"
