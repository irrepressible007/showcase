"""Settings come from the environment, so the same code runs locally, in tests and in production."""
import os
from typing import Any


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


def provider_settings_from_env() -> dict[str, dict[str, Any]]:
    """A gateway is switched on by setting all of its <PROVIDER>_<NAME> credentials, e.g. BKASH_APP_KEY."""
    from .payments import PROVIDER_CLASSES

    settings = {}
    for code, cls in PROVIDER_CLASSES.items():
        prefix = code.upper()
        values = {name: os.environ.get(f"{prefix}_{name.upper()}", "") for name in (*cls.REQUIRED, *cls.OPTIONAL)}
        if all(values[name] for name in cls.REQUIRED):
            settings[code] = {**values, "sandbox": env_bool(f"{prefix}_SANDBOX", True)}
    return settings


def database_url(raw: str) -> str:
    """Hosts hand out postgres:// URLs; SQLAlchemy needs to be told which driver to use."""
    for prefix in ("postgres://", "postgresql://"):
        if raw.startswith(prefix):
            return "postgresql+psycopg://" + raw.removeprefix(prefix)
    return raw


def load_config() -> dict[str, Any]:
    return {
        "SECRET_KEY": os.environ.get("SECRET_KEY", ""),
        "DATABASE_URL": database_url(os.environ.get("DATABASE_URL", "sqlite:///nexopay_core.db")),
        "SITE_URL": os.environ.get("SITE_URL", "http://127.0.0.1:5000").rstrip("/"),
        "HOLD_MINUTES": int(os.environ.get("HOLD_MINUTES", "10")),
        "HOLD_BEFORE_PAYMENT_MINUTES": int(os.environ.get("HOLD_BEFORE_PAYMENT_MINUTES", "3")),
        "MAX_HELD_PER_CLIENT": int(os.environ.get("MAX_HELD_PER_CLIENT", "20")),
        "PROXY_HOPS": int(os.environ.get("PROXY_HOPS", "0")),
        "MAX_TICKETS_PER_ORDER": int(os.environ.get("MAX_TICKETS_PER_ORDER", "10")),
        "ALLOW_MOCK_PAYMENTS": env_bool("ALLOW_MOCK_PAYMENTS"),
        "PAYMENT_PROVIDERS": provider_settings_from_env(),
    }
