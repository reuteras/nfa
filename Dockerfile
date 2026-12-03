FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

# Build: dependencies from uv.lock into /app/.venv (pyproject.toml allows <3.15)
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS builder
COPY --from=uv /uv /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Docs assets, pinned by version and checksum (curl stays in this stage)
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS static
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
WORKDIR /static
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && \
    curl -fsSLO https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2/swagger-ui-bundle.js && \
    curl -fsSLO https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2/swagger-ui.css && \
    curl -fsSLO https://cdn.jsdelivr.net/npm/redoc@2.1.5/bundles/redoc.standalone.js && \
    printf '%s  %s\n' \
        c50b94bbc4f02394326fb7aed1f4fb693b3677f4b3d3344e0d6131808cbf281f swagger-ui-bundle.js \
        8f33d996025317049d4a9864f421eab2b2a247872f388026fa94c654913259e7 swagger-ui.css \
        be5c3330c8c35b8fceb29a5b7552ad45bffc2fd9494fe2e1a82fa94179eb5f8f redoc.standalone.js \
        | sha256sum -c - && \
    chmod 644 ./*

FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
LABEL maintainer="anders.svensson.46@protonmail.com"
LABEL org.opencontainers.image.authors="anders.svensson.46@protonmail.com"
LABEL org.opencontainers.image.url="https://github.com/ansv46/nfa"
LABEL org.opencontainers.image.documentation="https://github.com/ansv46/nfa/blob/main/README.md"
LABEL org.opencontainers.image.source="https://github.com/ansv46/nfa"
LABEL org.opencontainers.image.title="ansv46/nfa"
LABEL org.opencontainers.image.description="Use nfstream from Arkime."

WORKDIR /app

RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* && \
    useradd -u 1000 -M -s /usr/sbin/nologin nfa && \
    mkdir -p /app/tmp && \
    chown nfa:nfa /app/tmp

COPY --from=static /static/ /app/static/
COPY --from=builder /app/.venv /app/.venv
# Only tracked files: config.ini is mounted at run time, never baked in.
COPY main.py config-default.ini ./

USER 1000
EXPOSE 5001
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:5001/docs', timeout=3)"]
CMD ["./.venv/bin/uvicorn", "main:app", "--port", "5001", "--host", "0.0.0.0"]
