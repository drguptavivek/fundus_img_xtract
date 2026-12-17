# syntax=docker/dockerfile:1.6

# ======================================================================
# COMMON BASE — shared runtime deps + uv
# ======================================================================
FROM python:3.13.9-slim AS common-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# ======================================================================
# OS PACKAGES + Postgres repo
# ======================================================================
# ======================================================================
# FIX APT MIRRORS → FORCE HTTPS (critical!)
# ======================================================================
RUN --mount=type=cache,target=/var/cache/apt \
    --mount=type=cache,target=/var/lib/apt/lists \
    set -eux; \
    rm -f /etc/apt/sources.list.d/debian.sources;\
    \
    printf "deb https://deb.debian.org/debian trixie main contrib non-free non-free-firmware\n\
deb https://deb.debian.org/debian trixie-updates main contrib non-free non-free-firmware\n\
deb https://deb.debian.org/debian-security trixie-security main contrib non-free non-free-firmware\n" \
    > /etc/apt/sources.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        logrotate \
        cron \
        libmagic1 \
        libpq5; \
    \
    install -d /usr/share/postgresql-common/pgdg; \
    curl -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc --fail \
        https://www.postgresql.org/media/keys/ACCC4CF8.asc; \
    echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] \
        https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-client-18; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# ======================================================================
# Post-Quantum age (>= 1.3.1, ML-KEM-768 + X25519) pinned by SHA-256
# ======================================================================
ARG TARGETARCH
ARG AGE_VERSION=1.3.1
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
        amd64) AGE_SHA256="bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377" ;; \
        arm64) AGE_SHA256="c6878a324421b69e3e20b00ba17c04bc5c6dab0030cfe55bf8f68fa8d9e9093a" ;; \
        *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}/age-v${AGE_VERSION}-linux-${TARGETARCH:-amd64}.tar.gz" \
        -o /tmp/age.tar.gz; \
    echo "${AGE_SHA256}  /tmp/age.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/age.tar.gz -C /tmp; \
    install -m 0755 /tmp/age/age /usr/local/bin/age; \
    install -m 0755 /tmp/age/age-keygen /usr/local/bin/age-keygen; \
    rm -rf /tmp/age /tmp/age.tar.gz; \
    age --version

# ======================================================================
# UV (dependencies are installed into the shared /app/.venv volume)
# ======================================================================
RUN pip install --no-cache-dir uv

# ======================================================================
# BASE — full runtime (includes OCR libs)
# ======================================================================
FROM common-base AS base

RUN --mount=type=cache,target=/var/cache/apt \
    --mount=type=cache,target=/var/lib/apt/lists \
    set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        tesseract-ocr \
        libgl1 \
        libglib2.0-0; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# ======================================================================
# Application code
# ======================================================================
COPY . .

RUN mkdir -p \
        /app/logs \
        /app/files \
        /var/log/fundus-img-xtract \
        /var/run/fundus-img-xtract \
    && chmod 755 \
        /app/logs \
        /app/files \
        /var/log/fundus-img-xtract \
        /var/run/fundus-img-xtract

# ======================================================================
# Logrotate + Cron setup
# ======================================================================
RUN cp /app/docker/logrotate.conf /etc/logrotate.d/fundus-img-xtract && \
    cp /app/docker/logrotate.cron /etc/cron.d/fundus-img-xtract && \
    chmod 0644 /etc/logrotate.d/fundus-img-xtract && \
    chmod 0644 /etc/cron.d/fundus-img-xtract && \
    touch /var/log/cron.log

EXPOSE 5001

ENTRYPOINT ["/bin/bash", "docker/entrypoint.sh"]
CMD ["uv", "run", "gunicorn", "-c", "gunicorn_config.py", "wsgi:application"]

# ======================================================================
# REQUIREMENTS EXPORTER — lightweight uv-only image
# ======================================================================
FROM common-base AS requirements-exporter

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# ======================================================================
# WEB BASE — runtime without OCR libs
# ======================================================================
FROM common-base AS web-base

COPY . .

RUN mkdir -p \
        /app/logs \
        /app/files \
        /var/log/fundus-img-xtract \
        /var/run/fundus-img-xtract \
    && chmod 755 \
        /app/logs \
        /app/files \
        /var/log/fundus-img-xtract \
        /var/run/fundus-img-xtract

RUN cp /app/docker/logrotate.conf /etc/logrotate.d/fundus-img-xtract && \
    cp /app/docker/logrotate.cron /etc/cron.d/fundus-img-xtract && \
    chmod 0644 /etc/logrotate.d/fundus-img-xtract && \
    chmod 0644 /etc/cron.d/fundus-img-xtract && \
    touch /var/log/cron.log

EXPOSE 5001

ENTRYPOINT ["/bin/bash", "docker/entrypoint.sh"]
CMD ["uv", "run", "gunicorn", "-c", "gunicorn_config.py", "wsgi:application"]

# ======================================================================
# VENV BUILDER — includes build tools for uv sync into shared volume
# ======================================================================
FROM common-base AS venv-builder

RUN --mount=type=cache,target=/var/cache/apt \
    --mount=type=cache,target=/var/lib/apt/lists \
    set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./

ENTRYPOINT []
CMD ["uv", "sync", "--frozen", "--no-dev"]

# ======================================================================
# OCR BASE — minimal runtime for OCR worker
# ======================================================================
FROM common-base AS ocr-base

RUN --mount=type=cache,target=/var/cache/apt \
    --mount=type=cache,target=/var/lib/apt/lists \
    set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        tesseract-ocr \
        libgl1 \
        libglib2.0-0; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY . .

ENTRYPOINT ["/bin/bash", "docker/entrypoint_ocr.sh"]
CMD ["uv", "run", "celery", "-A", "celery_worker", "worker", "--loglevel=info"]

# ======================================================================
# OCR VENV BUILDER — installs OCR deps into ocr venv volume
# ======================================================================
FROM ocr-base AS ocr-venv-builder

COPY requirements-ocr.txt ./

ENTRYPOINT []
CMD ["sh", "docker/build_venv.sh", "requirements-ocr.txt"]

# ======================================================================
# WEB VENV BUILDER — installs web deps into web venv volume
# ======================================================================
FROM web-base AS web-venv-builder

COPY requirements-web.txt ./

ENTRYPOINT []
CMD ["sh", "docker/build_venv.sh", "requirements-web.txt"]

# ======================================================================
# BEAT BASE — minimal runtime for celery beat
# ======================================================================
FROM common-base AS beat-base

COPY . .

ENTRYPOINT ["/bin/bash", "docker/entrypoint_beat.sh"]
CMD ["uv", "run", "celery", "-A", "celery_beat_app", "beat", "--loglevel=info"]

# ======================================================================
# BEAT VENV BUILDER — installs minimal deps into beat venv volume
# ======================================================================
FROM beat-base AS beat-venv-builder

COPY requirements-beat.txt ./

ENTRYPOINT []
CMD ["sh", "docker/build_venv.sh", "requirements-beat.txt"]

# ======================================================================
# GENERAL BASE — minimal runtime for celery general worker
# ======================================================================
FROM common-base AS general-base

COPY . .

ENTRYPOINT ["/bin/bash", "docker/entrypoint_general.sh"]
CMD ["uv", "run", "celery", "-A", "celery_worker", "worker", "--loglevel=info"]

# ======================================================================
# GENERAL VENV BUILDER — installs minimal deps into general venv volume
# ======================================================================
FROM general-base AS general-venv-builder

COPY requirements-general.txt ./

ENTRYPOINT []
CMD ["sh", "docker/build_venv.sh", "requirements-general.txt"]
