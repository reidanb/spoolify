"""Observe Recently Played publication without writing plays or exposing credentials."""
import argparse
import hashlib
import json
import os
import sqlite3
from pathlib import Path
import time
from urllib.parse import urlencode

import spotify_sync as sync


def run(seconds, interval):
    user = os.environ["SPOOLIFY_SPOTIFY_USER"]
    client_id = os.environ["SPOTIFY_CLIENT_ID"]
    path = Path("/app/spotify-state") / (hashlib.sha256(f"{user}\n{client_id}".encode()).hexdigest() + ".token")
    token = sync.token_request(client_id, grant_type="refresh_token", refresh_token=path.read_text().strip())
    sync.verify_validation_account(token["access_token"])
    if token.get("refresh_token"):
        sync.save_token(path, token["refresh_token"])
    access = token["access_token"]
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        requested = sync.utc_ms()
        try:
            response = sync.request_json(sync.RECENT + "?" + urlencode({"limit": 50}), access_token=access)
            events = []
            for item in response["items"]:
                cursor, track = sync.played_track(item)
                if track is not None:
                    event_track = item.get("track") or {}
                    events.append({"played_ms": cursor, "uri": track[1], "response_uri": event_track.get("uri"),
                                   "relinked": bool(event_track.get("linked_from"))})
            with sqlite3.connect(Path("/app/data", user, "spoolify.db").as_uri() + "?mode=ro", uri=True) as db:
                saved = db.execute("SELECT cursor FROM spotify_sync WHERE id=1").fetchone()
            print(json.dumps({"requested_ms": requested, "received_ms": sync.utc_ms(), "worker_cursor": saved[0] if saved else None,
                              "next": bool(response.get("next")), "events": events}), flush=True)
            time.sleep(interval)
        except sync.SpotifyError as error:
            print(json.dumps({"requested_ms": requested, "received_ms": sync.utc_ms(), "http_status": error.status}), flush=True)
            time.sleep(max(interval, error.retry_after))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=360)
    parser.add_argument("--interval", type=int, default=15)
    options = parser.parse_args()
    if not 1 <= options.seconds <= 900 or not 15 <= options.interval <= 120:
        parser.error("Use a bounded probe and at least 15 seconds between requests.")
    run(options.seconds, options.interval)
