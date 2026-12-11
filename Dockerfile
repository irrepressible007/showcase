FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY nexopay_core ./nexopay_core
RUN pip install ".[postgres,prod]"
COPY wsgi.py docker/start.sh ./

RUN useradd --create-home app
USER app

EXPOSE 8000
CMD ["sh", "start.sh"]
