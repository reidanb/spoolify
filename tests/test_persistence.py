"""
Persistence and compatibility tests: what survives a restart, the on-disk layout
that backups depend on, CLI/web storage sharing, and compatibility with databases
and deduplication hashes produced by existing installs.
"""

import hashlib
import importlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

import auth
from factories import SAMPLE_IMPORTABLE_ROWS, entry, sample_history
from importer import generate_hash

# Schema exactly as created by existing installs (db.init_db at the time of writing).
LEGACY_SCHEMA = """
CREATE TABLE plays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, track_uri TEXT, track_name TEXT, artist_name TEXT, album_name TEXT,
    ms_played INTEGER, platform TEXT, skipped INTEGER, hash TEXT UNIQUE
);
CREATE INDEX idx_artist ON plays(artist_name);
CREATE INDEX idx_track ON plays(track_name);
CREATE INDEX idx_ts ON plays(ts);
"""


def _restart_application():
    """Simulate a process restart: re-import modules so no in-memory state survives."""
    import api
    import db
    importlib.reload(db)
    importlib.reload(auth)
    importlib.reload(api)
    return api.app


def test_concurrent_first_use_publishes_one_complete_signing_key(isolated_env):
    ready = Barrier(8)

    def read_key(_):
        ready.wait(timeout=5)
        return auth._secret_key()

    with ThreadPoolExecutor(max_workers=8) as executor:
        keys = set(executor.map(read_key, range(8)))
    key = (isolated_env.data_dir / ".secret_key").read_text()
    assert keys == {key}
    assert len(key) == 64
    assert not list(isolated_env.data_dir.glob(".secret-*"))


def test_data_and_sessions_survive_restart(signed_in, import_zip, isolated_env):
    alice = signed_in("alice")
    assert import_zip(alice, sample_history()).status_code == 200
    session_token = alice.cookies[auth.SESSION_COOKIE]
    key_before = (isolated_env.data_dir / ".secret_key").read_text()

    app = _restart_application()

    with TestClient(app) as restarted:
        restarted.cookies.set(auth.SESSION_COOKIE, session_token)
        assert restarted.get("/auth/me").json() == {"username": "alice"}
        assert restarted.get("/stats").json()["data"]["overall"]["total_plays"] == SAMPLE_IMPORTABLE_ROWS
        assert restarted.post("/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
    assert (isolated_env.data_dir / ".secret_key").read_text() == key_before


def test_on_disk_layout(signed_in, import_zip, isolated_env):
    """The files a backup must capture. Changing this layout requires updating backups."""
    import_zip(signed_in("alice"), sample_history())
    signed_in("bob")
    present = sorted(str(p.relative_to(isolated_env.data_dir)).replace("\\", "/")
                     for p in isolated_env.data_dir.rglob("*") if p.is_file())
    assert present == [".secret_key", "alice/spoolify.db", "auth.db"]


def test_cli_import_is_visible_to_web_account_of_same_name(signed_in, isolated_env, monkeypatch, capsys):
    import main
    export = isolated_env.import_base / "Streaming_History_Audio_2023.json"
    export.write_text(json.dumps([entry("2023-05-01T10:00:00Z", uri="spotify:track:cli1")]), encoding="utf-8")

    monkeypatch.setattr(sys, "argv", ["main.py", "--user", "alice", "import", str(export)])
    main.main()
    assert "Inserted: 1" in capsys.readouterr().out

    alice = signed_in("alice")
    assert alice.get("/stats").json()["data"]["overall"]["total_plays"] == 1


def test_dedup_hash_is_stable():
    """
    Golden value: the hash identifies plays across imports. Changing its inputs or
    formula would make every existing row look new and duplicate historical data.
    """
    item = {"ts": "2023-06-01T10:00:00Z", "spotify_track_uri": "spotify:track:abc123", "ms_played": 240000}
    expected = "291c428c3cbcbfaacafe28c469d9687132f07894c1cb9d4f6abe3031a39f47ef"
    assert generate_hash(item) == hashlib.sha256(b"2023-06-01T10:00:00Zspotify:track:abc123240000").hexdigest()
    assert generate_hash(item) == expected


def test_existing_database_is_read_and_deduplicated_against(signed_in, import_zip, isolated_env):
    """A database written by an existing install keeps working, and re-importing adds nothing."""
    user_dir = isolated_env.data_dir / "alice"
    user_dir.mkdir(parents=True)
    rows = []
    for entries in sample_history().values():
        for item in entries:
            if not item["spotify_track_uri"]:
                continue
            key = f'{item["ts"]}{item["spotify_track_uri"]}{item["ms_played"]}'
            rows.append((
                item["ts"], item["spotify_track_uri"], item["master_metadata_track_name"],
                item["master_metadata_album_artist_name"], item["master_metadata_album_album_name"],
                item["ms_played"], item["platform"], int(item["skipped"]),
                hashlib.sha256(key.encode()).hexdigest(),
            ))
    with sqlite3.connect(user_dir / "spoolify.db") as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO plays (ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows,
        )
    conn.close()

    alice = signed_in("alice")
    assert alice.get("/stats").json()["data"]["overall"]["total_plays"] == SAMPLE_IMPORTABLE_ROWS
    totals = import_zip(alice, sample_history()).json()["totals"]
    assert totals["inserted"] == 0
    assert totals["duplicates"] == SAMPLE_IMPORTABLE_ROWS
