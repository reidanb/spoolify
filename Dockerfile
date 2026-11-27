# Docker Official Image, pinned to Alpine 3.24 for the supported Python 3.12 runtime.
FROM python:3.12.16-alpine3.24@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

# Keep the security fixes pinned until the base digest incorporates them.
RUN apk add --no-cache \
    'krb5-libs=1.22.3-r0' \
    'libcrypto3=3.5.9-r1' \
    'libssl3=3.5.9-r1' \
    'zlib=1.4-r0' \
    && rm -f /var/log/apk.log

WORKDIR /app

# Runtime dependencies only, installed from the hash-pinned lock (see requirements.in).
COPY requirements.txt .
RUN pip install --no-compile --no-cache-dir --disable-pip-version-check --require-hashes -r requirements.txt \
    && python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip

COPY api.py authentik.py archive_refresh.py auth.py backup.py db.py entrypoint.py importer.py integrity.py main.py playback.py playback_estimator.py queries.py query_data.py request_limits.py spotify_sync.py throttle.py ./
COPY frontend/ ./frontend/
RUN addgroup -g 10001 spoolify && adduser -D -H -u 10001 -G spoolify spoolify \
    && install -d -m 0700 -o 10001 -g 10001 /app/data /app/spotify-state
USER 10001:10001

VOLUME ["/app/data"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['SPOOLIFY_API_PORT'] + '/health', timeout=3).close()"]

ENV SPOOLIFY_DATA_DIR=data \
    SPOOLIFY_API_HOST=0.0.0.0 \
    SPOOLIFY_API_PORT=8000 \
    SPOOLIFY_LOG_LEVEL=INFO \
    PYTHONUNBUFFERED=1

CMD ["python", "entrypoint.py", "serve"]
