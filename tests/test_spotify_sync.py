import json
import sqlite3

import pytest

from playback import Observation

from importer import import_file_stats
from spotify_sync import Polling, RateLimit, fetch_recent, played_track, prepare_database, store_events


def spotify_event(played_at="2026-11-27T15:22:10.100Z"):
    return {
        "played_at": played_at,
        "track": {"uri": "spotify:track:example", "name": "Track", "duration_ms": 240000},
    }


def test_api_retries_and_archive_overlap_in_both_orders(tmp_path):
    archive = tmp_path / "history.json"
    archive.write_text(json.dumps([{
        "ts": "2026-11-27T15:22:10Z",
        "spotify_track_uri": "spotify:track:example",
        "ms_played": 124321,
    }]), encoding="utf-8")

    with sqlite3.connect(":memory:") as conn:
        prepare_database(conn)
        event = played_track(spotify_event())
        assert store_events(conn, [event]) == 1
        assert store_events(conn, [event]) == 0
        assert conn.execute("SELECT ms_played FROM listening_plays").fetchall() == [(None,)]
        assert conn.execute("SELECT cursor FROM spotify_sync").fetchone() == (event[0],)

        assert import_file_stats(conn, archive)["inserted"] == 1
        assert store_events(conn, [event]) == 0
        assert conn.execute("SELECT ms_played FROM listening_plays").fetchall() == [(124321,)]
        assert conn.execute("SELECT COUNT(*) FROM plays").fetchone() == (2,)
        assert import_file_stats(conn, archive)["duplicates"] == 1


def test_fetch_recent_follows_pagination_and_replays_cursor_boundary(monkeypatch):
    calls = []
    next_url = "https://api.spotify.com/v1/me/player/recently-played?before=123"

    def request(url, *, access_token):
        assert access_token == "temporary-access-token"
        calls.append(url)
        if len(calls) == 1:
            return {"items": [spotify_event()], "next": next_url}
        return {"items": [spotify_event("2026-11-27T15:22:09Z")], "next": None}

    monkeypatch.setattr("spotify_sync.request_json", request)
    events = fetch_recent("temporary-access-token", 100)
    assert len(events) == 2
    assert calls[0].endswith("?limit=50&after=99")
    assert calls[1] == next_url


def test_scheduler_intervals_and_shared_rate_limit():
    settings = Polling()
    assert settings.next_playback(Observation(0, "idle", 0), 15) == 60
    assert settings.next_playback(Observation(0, "idle", 0), 60) == 120
    assert settings.next_playback(Observation(0, "paused", 0), 15) == 30
    playing = Observation(0, "playing", 0, progress_ms=100_000, track_length_ms=200_000)
    closing = Observation(0, "playing", 0, progress_ms=180_000, track_length_ms=200_000)
    assert settings.next_playback(playing, 30) == 15
    assert settings.next_playback(closing, 15) == 5

    rate_limit = RateLimit()
    rate_limit.block(1_000, 120, 30)
    assert rate_limit.deadline == 121_000
    rate_limit.block(2_000, 0, 15)
    assert rate_limit.deadline == 121_000

def test_validation_authorization_rejects_wrong_profile_before_storing_token(tmp_path, monkeypatch):
    from spotify_sync import REDIRECT, authorize

    tokens = iter(("verifier", "test-state"))
    monkeypatch.setattr("spotify_sync.secrets.token_urlsafe", lambda _: next(tokens))
    monkeypatch.setattr("getpass.getpass", lambda _: REDIRECT + "?code=private-code&state=test-state")
    monkeypatch.setattr("spotify_sync.token_request", lambda *args, **kwargs: {"access_token": "access", "refresh_token": "refresh"})
    monkeypatch.setattr("spotify_sync.request_json", lambda *args, **kwargs: {"id": "somebody-else"})
    monkeypatch.setenv("SPOOLIFY_SPOTIFY_VALIDATION_ACCOUNT", "intended-account")
    path = tmp_path / "user.token"
    with pytest.raises(ValueError, match="did not match"):
        authorize("public-client-id", path)
    assert not path.exists()


def test_validation_request_trace_excludes_credentials_and_query(monkeypatch, capsys):
    import io
    from spotify_sync import RECENT, request_json

    class Opener:
        def open(self, request, timeout):
            response = io.BytesIO(b'{"items":[]}')
            response.status = 200
            return response

    monkeypatch.setenv("SPOOLIFY_SPOTIFY_VALIDATION_TRACE", "1")
    monkeypatch.setattr("spotify_sync.build_opener", lambda *args: Opener())
    assert request_json(RECENT + "?after=private-cursor", access_token="private-token") == {"items": []}
    output = capsys.readouterr().out.strip()
    trace = json.loads(output)
    assert trace["endpoint"] == "recently-played" and trace["status"] == 200
    assert "private" not in output

def test_worker_429_holds_playback_and_history_without_using_normal_poll_cadence(tmp_path, monkeypatch):
    import db
    import spotify_sync as sync

    monkeypatch.setattr(db, "DATA_DIR", str(tmp_path))
    token = tmp_path / "refresh.token"
    token.write_text("synthetic-refresh", encoding="utf-8")
    time_ms = 1_000
    calls = []

    def sleep(seconds):
        nonlocal time_ms
        time_ms += round(seconds * 1000)

    def recent(username, access_token):
        calls.append(("recent", time_ms))
        if len(calls) == 1:
            raise sync.SpotifyError(429, retry_after=40)
        raise KeyboardInterrupt

    def playback(*args):
        calls.append(("playback", time_ms))
        return 15

    monkeypatch.setattr(sync, "utc_ms", lambda: time_ms)
    monkeypatch.setattr(sync.time, "monotonic", lambda: time_ms / 1000)
    monkeypatch.setattr(sync.time, "sleep", sleep)
    monkeypatch.setattr(sync, "sync_once", recent)
    monkeypatch.setattr(sync, "observe", playback)
    monkeypatch.setattr(sync, "token_request", lambda *args, **kwargs: {"access_token": "synthetic-access", "expires_in": 3_600})
    with pytest.raises(KeyboardInterrupt):
        sync.run_worker("synthetic", "public-client", token, sync.Polling())
    assert calls == [("recent", 1_000), ("playback", 41_000), ("recent", 41_000)]

def test_resume_probe_is_opt_in_and_goes_back_to_paused_cadence():
    recently_paused = Observation(1_040_000, "paused", 5_000, changed_ms=1_000_000)
    established_pause = Observation(1_070_000, "paused", 5_000, changed_ms=1_000_000)
    assert Polling().next_playback(recently_paused, 5) == 30
    pilot = Polling(active=5, resume_probe=10, resume_window=60)
    assert pilot.next_playback(recently_paused, 5) == 10
    assert pilot.next_playback(established_pause, 10) == 30
    assert pilot.next_playback(Observation(1_080_000, "idle", 30_000), 30) == 60
