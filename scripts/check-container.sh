#!/usr/bin/env bash
# Exercise the image on an isolated Docker daemon with synthetic account data.
set -euo pipefail

image=${1:?Usage: scripts/check-container.sh IMAGE}
work=$(mktemp -d)
suffix=spoolify-check-$(basename "$work")
container=$suffix
volume=$suffix-data

cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker volume rm "$volume" >/dev/null 2>&1 || true
    rmdir "$work"
}
trap cleanup EXIT

docker volume create "$volume" >/dev/null

start() {
    docker run -d --name "$container" --init --cap-drop ALL \
        --security-opt no-new-privileges --memory 1g --pids-limit 128 \
        --mount "type=volume,source=$volume,target=/app/data" "$image" >/dev/null
    for _ in {1..45}; do
        if [[ $(docker inspect --format '{{.State.Health.Status}}' "$container") == healthy ]]; then
            return
        fi
        sleep 1
    done
    docker logs "$container"
    return 1
}

stop() {
    docker stop -t 30 "$container" >/dev/null
    docker logs "$container" 2>&1 | grep 'Application shutdown complete'
}

start
docker exec -i "$container" python - <<'PY'
import io
import json
import os
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

assert os.getuid() == 10001
data = Path("/app/data")
credentials = {"username": "releasecheck", "password": "synthetic-password-only",
               "setup_token": (data / ".setup_token").read_text().strip()}
request = Request("http://127.0.0.1:8000/auth/setup", json.dumps(credentials).encode(),
                  {"Content-Type": "application/json"})
with urlopen(request, timeout=10) as response:
    assert response.status == 200
    cookie = response.headers["Set-Cookie"].split(";", 1)[0]
(data / ".smoke-cookie").write_text(cookie)

archive = io.BytesIO()
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
    records = [{
        "ts": "2024-01-01T12:00:00Z",
        "ms_played": 60000,
        "spotify_track_uri": "spotify:track:release-smoke",
        "master_metadata_track_name": "Synthetic Track",
        "master_metadata_album_artist_name": "Synthetic Artist",
    }]
    bundle.writestr("Streaming_History_Audio_2024.json", json.dumps(records))
boundary = "spoolify-release-fixture"
body = (
    f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="fixture.zip"\r\n'
    "Content-Type: application/zip\r\n\r\n"
).encode() + archive.getvalue() + f"\r\n--{boundary}--\r\n".encode()
request = Request("http://127.0.0.1:8000/onboarding/import-zip", body, {
    "Cookie": cookie, "Content-Type": f"multipart/form-data; boundary={boundary}",
})
for expected in (1, 0):
    with urlopen(request, timeout=10) as response:
        assert json.load(response)["totals"]["inserted"] == expected
PY
stop
docker rm "$container" >/dev/null

start
docker exec -i "$container" python - <<'PY'
import json
from pathlib import Path
from urllib.request import Request, urlopen

cookie_file = Path("/app/data/.smoke-cookie")
request = Request("http://127.0.0.1:8000/auth/me", headers={"Cookie": cookie_file.read_text()})
with urlopen(request, timeout=10) as response:
    assert response.status == 200
request = Request("http://127.0.0.1:8000/stats", headers={"Cookie": cookie_file.read_text()})
with urlopen(request, timeout=10) as response:
    assert json.load(response)["data"]["overall"]["total_plays"] == 1
cookie_file.unlink()
PY
docker exec "$container" python entrypoint.py backup --output /tmp/spoolify-backup
docker exec "$container" sh -c '
    set -eu
    set -- /tmp/spoolify-backup/spoolify-*
    python entrypoint.py verify-backup "$1"
    SPOOLIFY_DATA_DIR=/tmp/spoolify-restored python entrypoint.py restore "$1"
    cmp /app/data/.secret_key /tmp/spoolify-restored/.secret_key
    python -c "import sqlite3; con = sqlite3.connect(\"/tmp/spoolify-restored/releasecheck/spoolify.db\"); assert con.execute(\"SELECT COUNT(*) FROM plays\").fetchone() == (1,)"
    python -c "import sqlite3; con = sqlite3.connect(\"/tmp/spoolify-restored/auth.db\"); assert con.execute(\"PRAGMA integrity_check\").fetchone() == (\"ok\",)"
'
stop
