"""Entry point for production servers: `gunicorn wsgi:app`."""
from nexopay_core import create_app

app = create_app()
