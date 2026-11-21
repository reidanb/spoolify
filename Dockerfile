# Base image pinned by digest for reproducible builds; Dependabot proposes updates.
FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# Temporary security override until the pinned base includes Debian's zlib fix.
RUN sed -i 's,http://deb.debian.org,https://deb.debian.org,g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends 'zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1' \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /var/log/apt/history.log /var/log/apt/term.log /var/log/dpkg.log /var/cache/ldconfig/aux-cache

WORKDIR /app

# Runtime dependencies only, installed from the hash-pinned lock (see requirements.in).
COPY requirements.txt .
RUN pip install --no-compile --no-cache-dir --disable-pip-version-check --require-hashes -r requirements.txt

COPY api.py auth.py backup.py db.py entrypoint.py importer.py integrity.py main.py queries.py query_data.py request_limits.py throttle.py ./
COPY frontend/ ./frontend/
RUN groupadd --gid 10001 spoolify && useradd --uid 10001 --gid 10001 --no-create-home spoolify \
    && install -d -m 0700 -o 10001 -g 10001 /app/data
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
