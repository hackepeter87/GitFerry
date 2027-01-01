FROM oven/bun:1.5.0-alpine@sha256:7e147893b5d516a55e86dddb9e2613c9ff255533f43d88ae870f5fc86e897645 AS frontend-build

RUN apk upgrade --no-cache

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN bun install --frozen-lockfile --ignore-scripts
COPY frontend ./
RUN bun run --bun build

FROM python:3.13.18-alpine3.25@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e

ARG GITFERRY_VERSION=0.5.0rc2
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

RUN apk upgrade --no-cache \
    && apk add --no-cache ca-certificates git \
    && addgroup -g 10001 gitferry \
    && adduser -D -u 10001 -G gitferry gitferry \
    && install -d -o gitferry -g gitferry -m 0700 \
        /var/lib/gitferry/state /var/lib/gitferry/packages /var/lib/gitferry/work

WORKDIR /app
COPY pyproject.toml README.md ./
COPY backend ./backend
COPY schemas ./schemas
COPY --from=frontend-build /build/frontend/dist ./frontend-dist
RUN python -m pip install --no-cache-dir --upgrade pip==26.3 setuptools==84.1.0 \
    && python -m pip install --no-cache-dir . \
    && python -m pip check \
    && python -m pip uninstall -y pip setuptools \
    && rm -rf /usr/local/lib/python3.13/ensurepip/_bundled

USER 10001:10001
EXPOSE 8080
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=6 \
    CMD ["python", "-m", "gitferry.healthcheck"]
CMD ["python", "-m", "gitferry.server"]
