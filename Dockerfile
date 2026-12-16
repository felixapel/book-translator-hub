FROM python:3.11-alpine@sha256:25976e9d34a0fab1f278cae931f34c8303d97bf0c0d7f85b6b4dcf641d7702a4

WORKDIR /app

ARG BUILD_VERSION=dev
ARG BUILD_REVISION=unknown
LABEL org.opencontainers.image.title="Book Translator Hub" \
      org.opencontainers.image.description="Bilingual LLM translation overlay for stock Calibre-Web-Automated and versioned Kavita EPUB readers" \
      org.opencontainers.image.source="https://github.com/felixapel/book-translator-hub" \
      org.opencontainers.image.url="https://github.com/felixapel/book-translator-hub" \
      org.opencontainers.image.documentation="https://github.com/felixapel/book-translator-hub#readme" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.version="$BUILD_VERSION" \
      org.opencontainers.image.revision="$BUILD_REVISION"
# Runtime contract read by the local operator (ADR-023): the engine and the
# bt-admin ABI versions this image implements.
LABEL io.book-translator.engine="python" \
      io.book-translator.admin-abi="1"

# Reserve the published service identity before package scripts allocate system
# users and groups. Keep ownership compatible with existing installations.
RUN addgroup -S -g 102 appuser \
 && adduser -S -D -H -u 101 -G appuser appuser

# nginx powers the proxy role. Pin reviewed runtime and base-package updates
# explicitly so an Alpine repository update cannot silently change the artifact.
RUN apk add --no-cache \
    busybox=1.37.0-r34 \
    busybox-binsh=1.37.0-r34 \
    krb5-libs=1.22.4-r0 \
    libcrypto3=3.5.10-r0 \
    libgomp=15.2.0-r5 \
    libssl3=3.5.10-r0 \
    libuuid=2.42.3-r1 \
    libxml2=2.13.9-r5 \
    musl=1.2.6-r3 \
    musl-utils=1.2.6-r3 \
    nginx=1.30.9-r0 \
    pcre2=10.49-r0 \
    sqlite-libs=3.54.1-r1 \
    ssl_client=1.37.0-r34 \
    zlib=1.4-r0

# Copy requirements and install. Then strip packaging tooling that is only needed
# to install wheels: setuptools/wheel/pip (and their vendored trees) are not used
# by the runtime and have historically carried HIGH Trivy findings.
COPY requirements/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt \
 && pip uninstall -y setuptools wheel pip \
 && rm -rf /root/.cache /tmp/pip-*

# Copy only runtime modules; tests, benchmarks, and operator helpers do not
# belong in the published execution artifact.
COPY auth.py deadline_http.py btctl_core.py cache.py envconfig.py epub_export.py feedback.py glossary.py hub_runtime.py reader_session.py server.py singleflight.py translator.py work_budget.py ./
COPY VERSION ./
COPY static/loader.js static/translator.css static/translator.js ./static/
COPY proxy/nginx-main.conf proxy/nginx.conf.template proxy/render_config.py ./proxy/
COPY proxy/edge_trust.py proxy/header_contract.py ./proxy/
COPY docker-entrypoint.sh ./
COPY bt_admin.py ./bt-admin
RUN chmod 755 docker-entrypoint.sh bt-admin

# Apply the existing private data-directory ownership and permissions.
RUN chmod -R a+rX /app \
 && mkdir -p /app/data \
 && chown appuser:appuser /app/data \
 && chmod 755 /app \
 && chmod 700 /app/data

# Set environment variables for the database path and LLM configuration
ENV DB_PATH="/app/data/translations.db"
ENV BT_CACHE_TTL_DAYS="90"
ENV BT_CACHE_MAX_ENTRIES="100000"
ENV BT_CACHE_HARDEN_EXISTING_DIR="true"
ENV PORT=8390
ENV PYTHONDONTWRITEBYTECODE=1

# Provider can be: local, openai, anthropic, gemini, groq, together, minimax, deepseek, openrouter
ENV LLM_PROVIDER="local"
ENV LLM_MODEL="gemma4-12b"
# LLM_API_KEY is intentionally NOT set as an ENV. Pass it at runtime via
# `docker run -e LLM_API_KEY=...` or `--env-file`. Baking it into the
# image (even as an empty default) shows up in `docker inspect` and
# `docker history`; for a multi-user image this is a footgun.

# Stability tunables (override at runtime). For a slow local model keep
# concurrency low; BT_LOCAL_URL must point at the host, not the container.
ENV BT_MAX_CONCURRENT="2"
ENV BT_TIMEOUT="60"
# Paragraphs per LLM call — >1 is much faster on slow models (1 = legacy).
ENV BT_BATCH_SIZE="5"

# 8390 = translation API. 8080 = injection proxy. BT_ROLE selects api, proxy,
# or the backwards-compatible combined mode. EXPOSE is documentation only.
EXPOSE 8390 8080 8081

# Probe the process selected by BT_ROLE. Combined/auto mode checks the API; its
# unprivileged monitor exits if nginx dies.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD if [ "${BT_ROLE:-auto}" = hub ]; then python /app/hub_runtime.py --healthcheck; else python -c "import os,urllib.request,sys; proxy=os.environ.get('BT_ROLE')=='proxy'; p=os.environ.get('BT_PROXY_PORT','8080') if proxy else os.environ.get('PORT','8390'); path='/bt-api/ping' if proxy else '/ping'; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{p}{path}', timeout=4).status==200 else 1)"; fi

# Both roles use unprivileged ports and write only to /app/data or /tmp.
USER appuser
ENTRYPOINT ["/app/docker-entrypoint.sh"]
