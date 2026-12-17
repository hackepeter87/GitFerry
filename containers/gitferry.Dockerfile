FROM node:24.24.0-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts
COPY frontend ./
RUN npm run build

FROM python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ARG GITFERRY_VERSION=0.5.0rc1
ARG GITFERRY_SOURCE_REVISION=unknown

LABEL org.opencontainers.image.title="GitFerry" \
    org.opencontainers.image.version="$GITFERRY_VERSION" \
    org.opencontainers.image.revision="$GITFERRY_SOURCE_REVISION" \
    org.opencontainers.image.licenses="Apache-2.0" \
    org.opencontainers.image.source="https://github.com/hackepeter87/GitFerry"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GITFERRY_RUNTIME_MANAGED=1 \
    GITFERRY_STATE_DB=/var/lib/gitferry/state/gitferry.sqlite3 \
    GITFERRY_PACKAGE_DIR=/var/lib/gitferry/packages \
    GITFERRY_WORK_DIR=/var/lib/gitferry/work \
    GITFERRY_FRONTEND_DIR=/app/frontend-dist

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=0 update \
    && apt-get -o Acquire::Retries=0 upgrade --yes \
    && apt-get -o Acquire::Retries=0 install --yes --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 gitferry \
    && install -d -o gitferry -g gitferry -m 0700 \
        /var/lib/gitferry/state /var/lib/gitferry/packages /var/lib/gitferry/work

WORKDIR /app
COPY pyproject.toml README.md ./
COPY backend ./backend
COPY schemas ./schemas
COPY --from=frontend-build /build/frontend/dist ./frontend-dist
RUN python -m pip install --no-cache-dir --upgrade pip==26.3 setuptools==84.1.0 \
    && python -m pip install --no-cache-dir .

USER 10001:10001
EXPOSE 8080
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=6 \
    CMD ["python", "-m", "gitferry.healthcheck"]
CMD ["python", "-m", "gitferry.server"]
