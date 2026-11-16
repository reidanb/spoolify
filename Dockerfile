# Base image pinned by digest for reproducible builds; Dependabot proposes updates.
FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

WORKDIR /app

# Runtime dependencies only, installed from the hash-pinned lock (see requirements.in).
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check --require-hashes -r requirements.txt

COPY . .

VOLUME ["/app/data"]

EXPOSE 8000

ENV SPOOLIFY_DATA_DIR=data \
    SPOOLIFY_API_HOST=0.0.0.0 \
    SPOOLIFY_API_PORT=8000 \
    SPOOLIFY_LOG_LEVEL=INFO

CMD ["python", "entrypoint.py", "serve"]
