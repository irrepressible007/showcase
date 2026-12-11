"""Nexopay core: event ticket checkout, Bangladeshi payment gateways and gate check-in."""
from typing import Any

from flask import Flask
from sqlalchemy.orm import sessionmaker
from werkzeug.middleware.proxy_fix import ProxyFix

from . import web
from .cli import register_cli
from .config import load_config
from .db import make_engine
from .payments import build_providers


def create_app(overrides: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(load_config())
    app.config.update(overrides or {})
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("Set SECRET_KEY: it signs every ticket's QR code.")
    if hops := app.config.get("PROXY_HOPS"):
        # Behind a load balancer every request comes from the balancer's address;
        # trust that many X-Forwarded-* hops to find the buyer's.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)

    engine = make_engine(app.config["DATABASE_URL"])
    app.extensions["nexopay.engine"] = engine
    app.extensions["nexopay.sessionmaker"] = sessionmaker(engine)
    app.extensions["nexopay.providers"] = build_providers(app.config)

    app.register_blueprint(web.bp)
    app.teardown_appcontext(web.close_db)
    web.register_filters(app)
    register_cli(app)
    return app
