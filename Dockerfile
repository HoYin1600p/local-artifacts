# syntax=docker/dockerfile:1

FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml LICENSE README.md ./
COPY src ./src
COPY scripts ./scripts

RUN pip install --upgrade pip \
    && pip install ".[server]" \
    && python scripts/bundle_vendor.py --verify \
    && python -c "import importlib.resources as r; p = r.files('local_artifacts.resources.vendor').joinpath('vendor-manifest.json'); assert p.is_file(), 'vendor-manifest.json missing from installed package'"

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    LOCAL_ARTIFACTS_DB_PATH=/data/artifacts.db \
    LOCAL_ARTIFACTS_BIND_PORT=8195

RUN groupadd --system --gid 10001 appuser \
    && useradd --system --uid 10001 --gid appuser --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown appuser:appuser /data

COPY --from=builder /opt/venv /opt/venv

USER appuser
WORKDIR /data

EXPOSE 8195

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('LOCAL_ARTIFACTS_BIND_PORT', '8195'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/v1/health', timeout=3).read()"

CMD ["local-artifacts-server"]
