"""Optional Spotify listening sidecar for one local Spoolify account."""

import argparse
import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from auth import user_exists
from db import get_connection, init_db
from importer import is_valid_timestamp
from playback import Observation, get_status, reconcile, reconstruct, savepoint, set_status, store_observation, utc_ms

ACCOUNTS = "https://accounts.spotify.com"
RECENT = "https://api.spotify.com/v1/me/player/recently-played"
PLAYER = "https://api.spotify.com/v1/me/player"
PROFILE = "https://api.spotify.com/v1/me"
REDIRECT = "http://127.0.0.1:8765/callback"
SOURCE = "spotify-api"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class SpotifyError(Exception):
    def __init__(self, status, retry_after=0, invalid_grant=False):
        super().__init__(f"Spotify returned HTTP {status}")
        self.status = status
        self.retry_after = retry_after
        self.invalid_grant = invalid_grant


def request_json(url, *, form=None, access_token=None):
    body = urlencode(form).encode() if form is not None else None
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    request = Request(url, data=body, headers=headers)
    response_status = None
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            response_status = response.status
            return None if response.status == 204 else json.load(response)
    except HTTPError as error:
        response_status = error.code
        with error:
            retry = error.headers.get("Retry-After", "")
            invalid_grant = False
            if error.code == 400 and url == ACCOUNTS + "/api/token":
                try:
                    invalid_grant = json.load(error).get("error") == "invalid_grant"
                except (ValueError, AttributeError):
                    pass
        raise SpotifyError(error.code, int(retry) if retry.isascii() and retry.isdecimal() else 0, invalid_grant) from None
    finally:
        if os.environ.get("SPOOLIFY_SPOTIFY_VALIDATION_TRACE") == "1":
            endpoint = urlsplit(url).path.rsplit("/", 1)[-1]
            print(json.dumps({"type": "spotify_request", "endpoint": endpoint, "status": response_status, "utc_ms": utc_ms()}), flush=True)


def token_request(client_id, **form):
    return request_json(ACCOUNTS + "/api/token", form={"client_id": client_id, **form})


def save_token(path, refresh_token):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(refresh_token)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def verify_validation_account(access_token):
    expected = os.environ.get("SPOOLIFY_SPOTIFY_EXPECTED_ACCOUNT") or os.environ.get("SPOOLIFY_SPOTIFY_VALIDATION_ACCOUNT")
    if not expected:
        return False
    profile = request_json(PROFILE, access_token=access_token) or {}
    if expected not in (profile.get("id"), profile.get("account_id")):
        raise ValueError("OAuth account did not match the intended Spotify account")
    return True


def authorize(client_id, path):
    from getpass import getpass

    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT,
        "scope": "user-read-recently-played user-read-playback-state", "state": state,
        "code_challenge_method": "S256", "code_challenge": challenge, "show_dialog": "true",
    })
    print(f"Open this URL in your browser:\n{ACCOUNTS}/authorize?{query}")
    callback = urlsplit(getpass("Paste the full redirect URL from the browser: ").strip())
    values = parse_qs(callback.query)
    if callback._replace(query="", fragment="").geturl() != REDIRECT or values.get("state") != [state] or len(values.get("code", [])) != 1:
        raise ValueError("Spotify authorization was denied or the redirect did not match")
    token = token_request(client_id, grant_type="authorization_code", code=values["code"][0],
                          redirect_uri=REDIRECT, code_verifier=verifier)
    if verify_validation_account(token["access_token"]):
        print("Spotify OAuth account verified against the expected account.")
    save_token(path, token["refresh_token"])
    print("Spotify authorization saved.")


def played_track(item):
    timestamp = item["played_at"]
    if not is_valid_timestamp(timestamp):
        raise ValueError("Spotify returned an invalid playback timestamp")
    played_at = datetime.fromisoformat(timestamp).astimezone(timezone.utc)
    cursor = (played_at - EPOCH) // timedelta(milliseconds=1)
    track = item.get("track")
    if not track:
        return cursor, None
    uri = (track.get("linked_from") or {}).get("uri") or track.get("uri", "")
    if not uri.startswith("spotify:track:"):
        return cursor, None
    ts = played_at.isoformat().replace("+00:00", "Z")
    artist = track.get("artists") or []
    identity = hashlib.sha256(f"{ts}\n{uri}".encode()).hexdigest()
    return cursor, (ts, uri, track.get("name"), artist[0].get("name") if artist else None,
                    (track.get("album") or {}).get("name"), SOURCE, f"{SOURCE}:{identity}")


def fetch_recent(access_token, cursor):
    query = {"limit": 50}
    if cursor is not None:
        query["after"] = max(0, cursor - 1)
    url = f"{RECENT}?{urlencode(query)}"
    visited = set()
    events = []
    while url:
        if not url.startswith(RECENT + "?") or url in visited or len(visited) >= 100:
            raise ValueError("Spotify returned an invalid pagination sequence")
        visited.add(url)
        page = request_json(url, access_token=access_token)
        events.extend(played_track(item) for item in page["items"])
        url = page.get("next")
    return events


def prepare_database(conn):
    init_db(conn)
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS spotify_sync (id INTEGER PRIMARY KEY CHECK (id = 1), cursor INTEGER NOT NULL)")


def store_events(conn, events):
    with savepoint(conn, "recent_events"):
        inserted = 0
        if events:
            result = conn.executemany("""
                INSERT OR IGNORE INTO plays (ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash)
                VALUES (?, ?, ?, ?, ?, NULL, ?, NULL, ?)
            """, (row for _, row in events if row is not None))
            inserted = result.rowcount
            conn.execute("""
                INSERT INTO spotify_sync (id, cursor) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET cursor = max(cursor, excluded.cursor)
            """, (max(cursor for cursor, _ in events),))
            if inserted:
                reconcile(conn)
        set_status(conn, last_recent_success=utc_ms())
        return inserted


def sync_once(username, access_token):
    with closing(get_connection(username)) as conn:
        prepare_database(conn)
        saved = conn.execute("SELECT cursor FROM spotify_sync WHERE id = 1").fetchone()
        events = fetch_recent(access_token, saved[0] if saved else None)
        return store_events(conn, events)


@dataclass(frozen=True)
class Polling:
    recent: int = 600
    active: int = 15
    near_end: int = 5
    paused: int = 30
    idle_min: int = 60
    idle_max: int = 120
    end_window: int = 25
    resume_probe: int = 10
    resume_window: int = 0

    @classmethod
    def from_environment(cls):
        defaults = cls()
        names = ("active", "near_end", "paused", "idle_min", "idle_max", "end_window", "resume_probe")
        config = cls(
            recent=int(os.environ.get("SPOOLIFY_SPOTIFY_INTERVAL", str(defaults.recent))),
            resume_window=int(os.environ.get("SPOOLIFY_SPOTIFY_RESUME_WINDOW", "0")),
            **{name: int(os.environ.get(f"SPOOLIFY_SPOTIFY_{name.upper()}", str(getattr(defaults, name)))) for name in names},
        )
        if not all(1 <= getattr(config, name) <= 900 for name in (*names, "recent")):
            raise ValueError("Polling settings must be between 1 and 900 seconds")
        if not config.near_end <= config.active <= config.paused <= config.idle_min <= config.idle_max:
            raise ValueError("Polling settings must increase from near-end to idle")
        if not 0 <= config.resume_window <= 120:
            raise ValueError("Resume probe window must be between 0 and 120 seconds")
        return config

    def next_playback(self, observation, previous_interval):
        if observation.state == "paused":
            if (self.resume_window and observation.changed_ms is not None
                    and 0 <= observation.observed_ms - observation.changed_ms < self.resume_window * 1000):
                return min(self.resume_probe, self.paused)
            return self.paused
        if observation.state != "playing":
            return min(self.idle_max, max(self.idle_min, previous_interval * 2 if previous_interval >= self.idle_min else self.idle_min))
        duration = observation.track_length_ms
        if type(duration) is int and 0 <= duration - observation.progress_ms <= self.end_window * 1000:
            return self.near_end
        return self.active


class RateLimit:
    """A single deadline gates both playback and history requests."""

    def __init__(self, deadline=0):
        self.deadline = deadline

    def block(self, now, retry_after, fallback):
        self.deadline = max(self.deadline, now + 1000 * max(retry_after, fallback))


def update_worker(username, **values):
    with closing(get_connection(username)) as conn, conn:
        set_status(conn, **values)


def observe(username, access_token, config, previous_interval):
    started = time.monotonic()
    payload = request_json(PLAYER, access_token=access_token)
    response_ms = round((time.monotonic() - started) * 1000)
    now = utc_ms()
    sample = Observation.from_response(now, payload, previous_interval * 1000)
    interval = config.next_playback(sample, previous_interval)
    # Each stored sample records the planned time until the next one.
    sample = replace(sample, interval_ms=interval * 1000, response_ms=response_ms)
    with closing(get_connection(username)) as conn, savepoint(conn, "playback_poll"):
        store_observation(conn, sample)
        set_status(conn, last_playback_success=now, playback_state=sample.state)
    return interval


def mark_gap(username, interval, reason):
    with closing(get_connection(username)) as conn, savepoint(conn, "playback_gap"):
        conn.execute("UPDATE playback_status SET value = value WHERE 0")
        previous = conn.execute("SELECT state FROM playback_observations ORDER BY observed_ms DESC LIMIT 1").fetchone()
        if not previous or previous[0] != "gap":
            store_observation(conn, Observation(utc_ms(), "gap", interval * 1000))
        set_status(conn, playback_state=reason)


def run_worker(username, client_id, path, config):
    with closing(get_connection(username)) as conn:
        prepare_database(conn)
        rate_limit = RateLimit(get_status(conn).get("rate_limited_until", 0))
    mark_gap(username, config.active, "starting")
    access_token = None
    expires_at = 0
    playback_interval = config.active
    due = {"recent": 0, "playback": 0}
    failures = dict.fromkeys(due, 0)
    auth_wait = False
    while True:
        now = utc_ms()
        try:
            update_worker(username, heartbeat=now, worker_state="running" if path.exists() else "authorization_required")
        except sqlite3.Error:
            time.sleep(2)
            continue
        if not path.exists():
            if not auth_wait:
                mark_gap(username, config.active, "authorization_required")
                print("Spotify authorization is missing or expired. Run authorize again.", flush=True)
            auth_wait = True
            access_token = None
            time.sleep(min(config.idle_min, 30))
            continue
        auth_wait = False
        task = min(due, key=due.get)
        ready = max(due[task], rate_limit.deadline)
        if ready > now:
            time.sleep(min(30, (ready - now) / 1000))
            continue
        interval = config.recent if task == "recent" else config.active
        try:
            if not access_token or time.monotonic() >= expires_at:
                token = token_request(client_id, grant_type="refresh_token", refresh_token=path.read_text(encoding="utf-8").strip())
                verify_validation_account(token["access_token"])
                if token.get("refresh_token"):
                    save_token(path, token["refresh_token"])
                access_token = token["access_token"]
                expires_at = time.monotonic() + max(0, int(token["expires_in"]) - 60)
            if task == "recent":
                inserted = sync_once(username, access_token)
                if inserted:
                    print(f"Imported {inserted} Spotify plays.", flush=True)
            else:
                playback_interval = observe(username, access_token, config, playback_interval)
                interval = playback_interval
            failures[task] = 0
            due[task] = utc_ms() + interval * 1000
            if rate_limit.deadline:
                update_worker(username, rate_limited_until=0)
                rate_limit.deadline = 0
        except (SpotifyError, URLError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as error:
            failures[task] += 1
            retry = min(900, 15 * 2 ** min(failures[task] - 1, 6))
            reason = "request_failed"
            if isinstance(error, SpotifyError):
                if error.invalid_grant:
                    path.unlink(missing_ok=True)
                    continue
                if error.status == 401:
                    access_token = None
                if error.status == 403 and task == "playback":
                    reason = "authorization_required"
                    retry = config.recent
                if error.status == 429:
                    rate_limit.block(utc_ms(), error.retry_after, retry)
                    retry = max(retry, error.retry_after)
                    reason = "rate_limited"
            due[task] = utc_ms() + retry * 1000
            try:
                if reason == "rate_limited":
                    update_worker(username, rate_limited_until=rate_limit.deadline)
                if task == "playback" or reason == "rate_limited":
                    mark_gap(username, config.active, reason)
            except sqlite3.Error:
                print("Spotify worker could not persist its status.", flush=True)
            print(f"Spotify {task} request failed ({error if isinstance(error, SpotifyError) else type(error).__name__}).", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("authorize", "run", "rebuild", "forget-authorization"))
    args = parser.parse_args()
    username = os.environ.get("SPOOLIFY_SPOTIFY_USER", "")
    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "")
    if not username or not user_exists(username):
        parser.error("Set SPOOLIFY_SPOTIFY_USER to an existing Spoolify account.")
    if args.command == "rebuild":
        with closing(get_connection(username)) as conn:
            prepare_database(conn)
            reconstruct(conn)
        return
    if not client_id:
        parser.error("Set SPOTIFY_CLIENT_ID.")
    try:
        config = Polling.from_environment()
    except ValueError as exc:
        parser.error(str(exc))
    state_dir = Path(os.environ.get("SPOOLIFY_SPOTIFY_STATE_DIR", "/app/spotify-state"))
    path = state_dir / (hashlib.sha256(f"{username}\n{client_id}".encode()).hexdigest() + ".token")
    if args.command == "forget-authorization":
        path.unlink(missing_ok=True)
        return
    if args.command == "authorize":
        try:
            authorize(client_id, path)
        except (SpotifyError, OSError, ValueError, KeyError) as error:
            raise SystemExit(f"Spotify authorization failed ({type(error).__name__}).") from None
    else:
        run_worker(username, client_id, path, config)


if __name__ == "__main__":
    main()
