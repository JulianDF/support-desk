# Pinned to a Python patch release. For a fully reproducible base, also pin the image digest:
#   docker buildx imagetools inspect python:3.12.7-slim-bookworm   (copy the top-level Digest)
# then write FROM python:3.12.7-slim-bookworm@sha256:<digest>
FROM python:3.12.7-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app /data \
    && chown app:app /app /data

WORKDIR /app

COPY pyproject.toml requirements.lock README.md LICENSE ./
COPY support_desk ./support_desk
COPY demo ./demo
COPY brand ./brand
COPY config ./config

# Regular (non-editable) install with pinned dependency versions from requirements.lock.
# brand/ and config/ stay in /app and are found from the working directory; demo/ is installed as a package.
RUN pip install -c requirements.lock ".[anthropic,openai]" \
    && chown -R app:app /app

USER app

# The package is installed into site-packages, so point the default brand kit at the copy in /app.
ENV SUPPORT_DESK_DATA_DIR=/data \
    SUPPORT_DESK_DEFAULT_BRAND_DIR=/app/brand/default
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python", "-m", "support_desk"]
