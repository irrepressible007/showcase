"""Payment gateways behind one interface. base.py holds the contract; flow.py applies it."""
from collections.abc import Mapping
from typing import Any

from .base import CallbackRef, Outcome, PaymentProvider, Redirect, RefundResult
from .bkash import BkashProvider
from .http import PaymentError
from .mock import MockProvider
from .nagad import NagadProvider
from .sslcommerz import SSLCommerzProvider

PROVIDER_CLASSES: dict[str, type[PaymentProvider]] = {
    cls.code: cls for cls in (BkashProvider, NagadProvider, SSLCommerzProvider)
}

__all__ = [
    "PROVIDER_CLASSES",
    "CallbackRef",
    "Outcome",
    "PaymentError",
    "PaymentProvider",
    "Redirect",
    "RefundResult",
    "build_providers",
]


def build_providers(config: Mapping[str, Any]) -> dict[str, PaymentProvider]:
    """One instance per gateway with credentials configured, plus the mock gateway when allowed."""
    site_url = config["SITE_URL"]
    providers: dict[str, PaymentProvider] = {
        code: PROVIDER_CLASSES[code](settings, site_url=site_url)
        for code, settings in config["PAYMENT_PROVIDERS"].items()
    }
    if config.get("ALLOW_MOCK_PAYMENTS"):
        providers[MockProvider.code] = MockProvider({}, site_url=site_url)
    return providers
