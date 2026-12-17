FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app /data \
    && chown app:app /app /data

WORKDIR /app

COPY pyproject.toml README.md ./
COPY support_desk ./support_desk
COPY demo ./demo
COPY brand ./brand
COPY config ./config

# Editable install keeps the package next to brand/, demo/ and config/, which the app finds relative to its own path.
RUN pip install -e ".[anthropic,openai]" \
    && chown -R app:app /app

USER app

ENV SUPPORT_DESK_DATA_DIR=/data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python", "-m", "support_desk"]
