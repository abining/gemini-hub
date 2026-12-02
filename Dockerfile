FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim AS builder

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-default-groups

# Assemble strictly allowlisted corresponding source tree and package reproducible tarball
COPY pyproject.toml uv.lock LICENSE THIRD_PARTY_NOTICES.md README.md Dockerfile compose.yaml .dockerignore .gitignore .env.example /src/
COPY .github/workflows/image.yml /src/.github/workflows/image.yml
COPY app/ /src/app/
COPY hub/ /src/hub/
COPY web/ /src/web/
COPY extension/ /src/extension/
COPY scripts/ /src/scripts/

RUN python3 /src/scripts/package-source.py --root /src --output /tmp/gemini-hub-source.tar.gz --require-extension \
    && python3 /src/scripts/package-extension.py --root /src/extension --output /tmp/gemini-hub-extension.zip


FROM python:3.13-slim-trixie AS runtime

LABEL org.opencontainers.image.title="Gemini Hub" \
      org.opencontainers.image.description="Self-hosted multi-account Gemini APP gateway and Chinese web application" \
      org.opencontainers.image.licenses="AGPL-3.0"

USER root

WORKDIR /app

# Optional Debian mirror host/URL (empty preserves official Debian apt sources; TLS/GPG checks stay enabled)
ARG DEBIAN_MIRROR=""

RUN set -eux; \
    if [ -n "$DEBIAN_MIRROR" ]; then \
        mirror="${DEBIAN_MIRROR%/}"; \
        case "$mirror" in \
            https://*|http://*) \
                echo "$mirror" | grep -Eq '^https?://[A-Za-z0-9.-]+(:[0-9]+)?$' || { echo "Invalid DEBIAN_MIRROR URL: $DEBIAN_MIRROR" >&2; exit 2; }; \
                for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do \
                    [ -f "$f" ] && sed -i -E "s|https?://deb\.debian\.org|${mirror}|g; s|https?://security\.debian\.org|${mirror}|g" "$f"; \
                done ;; \
            *) \
                echo "$mirror" | grep -Eq '^[A-Za-z0-9.-]+(:[0-9]+)?$' || { echo "Invalid DEBIAN_MIRROR host: $DEBIAN_MIRROR" >&2; exit 2; }; \
                for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do \
                    [ -f "$f" ] && sed -i "s|deb\.debian\.org|${mirror}|g; s|security\.debian\.org|${mirror}|g" "$f"; \
                done ;; \
        esac; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates tini; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --system --gid 10001 ghub; \
    useradd --system --uid 10001 --gid ghub --home-dir /app --shell /usr/sbin/nologin ghub; \
    mkdir -p /app/data /app/secrets /app/source; \
    chown -R 10001:10001 /app/data /app/secrets; \
    chmod 700 /app/data /app/secrets; \
    chmod 755 /app/source

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HUB_ENV="production" \
    HUB_HOST="0.0.0.0" \
    HUB_PORT="18620" \
    HUB_DATA_DIR="/app/data" \
    HUB_MASTER_KEY_FILE="/app/secrets/master.key" \
    HUB_REQUIRE_MASTER_KEY="true" \
    HUB_COOKIE_SECURE="true" \
    HUB_LOG_LEVEL="INFO"

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /tmp/gemini-hub-source.tar.gz /app/source/gemini-hub-source.tar.gz
COPY LICENSE THIRD_PARTY_NOTICES.md ./
COPY app/ app/
COPY hub/ hub/
# Ship the same-origin frontend and its vendored dependencies.
COPY web/ web/
# Ship the MV3 browser extension for allowlisted ZIP packaging/download.
COPY extension/ extension/

USER 10001:10001

EXPOSE 18620

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import json, os, urllib.request; port = os.environ.get('HUB_PORT', '18620'); resp = urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=4); body = json.loads(resp.read()); assert resp.status == 200 and body.get('status') == 'ok'"]

ENTRYPOINT ["/usr/bin/tini", "--"]

CMD ["python", "-m", "hub"]
