import json
import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from backup import create_backup, restore_backup, verify_backup
from db import init_db
from importer import import_file_stats
from playback import Observation, duration_breakdown, get_status, reconstruct, store_observation
from query_data import get_overall_stats, get_wrapped
from spotify_sync import played_track, prepare_database, store_events


BASE = 1_767_225_600_000
TRACK = "spotify:track:sample"


def sample(t, position_ms, state="playing", uri=TRACK, device="one", changed_ms=0):
    if state == "gap":
        return Observation(BASE + t * 1000, "gap", 15_000)
    return Observation(BASE + t * 1000, state, 15_000, device, uri, "Example", "Artist", "Album",
                       position_ms, changed_ms, 100_000)


def archive_row(path, stamp, duration):
    path.write_text(json.dumps([{"ts": stamp, "spotify_track_uri": TRACK, "ms_played": duration, "skipped": True}]), encoding="utf-8")
    return path


def recent(stamp):
    return played_track({"played_at": stamp, "track": {"uri": TRACK, "name": "Example"}})


def test_controlled_playback_and_deterministic_rebuild():
    with closing(sqlite3.connect(":memory:")) as conn:
        init_db(conn)
        cases = (
            sample(0, 0), sample(15, 15_000),                    # natural progress
            sample(30, 20_000, "paused"), sample(45, 20_000, "paused"),
            sample(60, 20_000), sample(75, 35_000),               # resume
            sample(90, 78_000), sample(105, 93_000),              # seek, then progress
            sample(110, 2_000), sample(125, 17_000),              # same-track repeat
            sample(140, 17_000),                                 # stale position
            sample(155, 3_000, uri="spotify:track:other"),        # new track
            sample(170, 18_000, uri="spotify:track:other"),
            sample(185, 33_000, uri="spotify:track:other", device="two"),
            sample(200, 48_000, uri="spotify:track:other", device="two"),
            sample(215, None, "gap"),                             # outage/restart
            sample(260, 10_000), sample(275, 25_000),
        )
        for observation in cases:
            store_observation(conn, observation, version=1)
        store_observation(conn, cases[-1], version=1)                        # retried write
        expected = [(45_000,), (15_000,), (15_000,), (15_000,), (15_000,)]
        query = "SELECT listened_ms FROM playback_sessions ORDER BY id"
        assert conn.execute(query).fetchall() == expected
        assert conn.execute("SELECT COUNT(*) FROM playback_observations").fetchone() == (len(cases),)
        assert get_status(conn)["gaps"] >= 1
        reconstruct(conn, version=1)
        assert conn.execute(query).fetchall() == expected
        assert duration_breakdown(conn)["estimated_ms"] == 105_000


@pytest.mark.parametrize("archive_first", [True, False])
def test_archive_and_recent_reconcile_with_session_without_destroying_evidence(tmp_path, archive_first):
    with closing(sqlite3.connect(":memory:")) as conn:
        prepare_database(conn)
        stamp = "2026-01-01T00:00:15Z"
        path = archive_row(tmp_path / "archive.json", stamp, 14_500)
        for observation in (sample(0, 0), sample(15, 15_000), Observation(BASE + 16_000, "idle", 60_000)):
            store_observation(conn, observation)
        assert duration_breakdown(conn)["estimated_ms"] == 15_000

        for operation in ([lambda: import_file_stats(conn, path), lambda: store_events(conn, [recent(stamp)])]
                          if archive_first else [lambda: store_events(conn, [recent(stamp)]), lambda: import_file_stats(conn, path)]):
            operation()
        assert import_file_stats(conn, path)["inserted"] == 0
        assert store_events(conn, [recent(stamp)]) == 0
        assert conn.execute("SELECT COUNT(*) FROM plays").fetchone() == (2,)
        assert conn.execute("SELECT COUNT(*) FROM playback_sessions").fetchone() == (1,)
        assert get_overall_stats(conn)["total_plays"] == 1
        assert duration_breakdown(conn) == {"recorded_ms": 14_500, "estimated_ms": 0, "unknown_plays": 0}
        assert get_wrapped(conn, "2026")["duration_quality"]["recorded_ms"] == 14_500


def test_ambiguity_preserves_both_candidates_and_does_not_credit_provisional_duplicates(tmp_path):
    with closing(sqlite3.connect(":memory:")) as conn:
        prepare_database(conn)
        stamp = "2026-01-01T00:00:15.100Z"
        store_events(conn, [recent(stamp), recent("2026-01-01T00:00:15.200Z")])
        import_file_stats(conn, archive_row(tmp_path / "archive.json", "2026-01-01T00:00:15Z", 30_000))
        assert conn.execute("SELECT COUNT(*) FROM plays").fetchone() == (3,)
        assert conn.execute("SELECT COUNT(*) FROM playback_links").fetchone() == (0,)
        assert get_status(conn)["unresolved_matches"] == 2
        assert get_overall_stats(conn)["total_plays"] == 1


def test_legacy_migration_backup_restore_and_rollback(tmp_path):
    old = tmp_path / "old"
    old_path = old / "account" / "spoolify.db"
    old_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(old / "auth.db")) as auth, auth:
        auth.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
        auth.execute("INSERT INTO users VALUES (1, 'account')")
    with closing(sqlite3.connect(old_path)) as conn, conn:
        conn.execute("""CREATE TABLE plays (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, track_uri TEXT,
                     track_name TEXT, artist_name TEXT, album_name TEXT, ms_played INTEGER, platform TEXT, skipped INTEGER, hash TEXT UNIQUE)""")
        conn.execute("INSERT INTO plays (ts, ms_played, platform, skipped) VALUES ('2026-01-01T00:00:00Z', 0, 'spotify-api', 0)")
        conn.execute("INSERT INTO plays (ts, ms_played, skipped) VALUES ('2026-01-01T00:00:01Z', 60000, 0)")
        conn.execute("""CREATE TRIGGER spotify_archive_replaces_api_play AFTER INSERT ON plays
                        BEGIN DELETE FROM plays WHERE platform = 'spotify-api'; END""")

    pre = create_backup(old, tmp_path / "backups")
    with closing(sqlite3.connect(old_path)) as conn:
        prepare_database(conn)
        prepare_database(conn)
        assert conn.execute("SELECT id, ms_played, skipped FROM plays ORDER BY id").fetchall() == [(1, None, None), (2, 60000, 0)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'trigger'").fetchone()
        assert get_wrapped(conn, "2026")["skip_stats"]["skip_rate"] == 0
        assert duration_breakdown(conn)["unknown_plays"] == 1
        store_observation(conn, sample(0, 0))
        store_observation(conn, sample(15, 15_000))

    after = create_backup(old, tmp_path / "new-backups")
    verify_backup(after)
    restored = tmp_path / "restored"
    restore_backup(after, restored)
    with closing(sqlite3.connect(restored / "account" / "spoolify.db")) as conn:
        assert duration_breakdown(conn)["estimated_ms"] == 15_000
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    rolled_back = tmp_path / "rolled-back"
    restore_backup(pre, rolled_back)
    with closing(sqlite3.connect(rolled_back / "account" / "spoolify.db")) as conn:
        assert conn.execute("SELECT id, ms_played FROM plays ORDER BY id").fetchall() == [(1, 0), (2, 60000)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'playback_observations'").fetchone()


def test_gap_and_restart_can_keep_a_session_without_crediting_the_gap(tmp_path):
    path = tmp_path / "spoolify.db"
    with closing(sqlite3.connect(path)) as conn:
        init_db(conn)
        store_observation(conn, sample(0, 0))
        store_observation(conn, sample(15, 15_000))
    with closing(sqlite3.connect(path)) as conn:
        init_db(conn)
        store_observation(conn, sample(30, None, "gap"))
        store_observation(conn, sample(70, 70_000))
        store_observation(conn, sample(85, 85_000))
        assert conn.execute("SELECT listened_ms FROM playback_sessions").fetchall() == [(30_000,)]
        reconstruct(conn)
        assert conn.execute("SELECT listened_ms FROM playback_sessions").fetchall() == [(30_000,)]


def test_sampler_waits_for_concurrent_sqlite_writer(tmp_path):
    path = tmp_path / "spoolify.db"
    ready = Event()

    def add_sample():
        with closing(sqlite3.connect(path, timeout=5)) as conn:
            ready.set()
            store_observation(conn, sample(0, 0))

    with closing(sqlite3.connect(path)) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        init_db(writer)
        writer.execute("BEGIN IMMEDIATE")
        pending = pool.submit(add_sample)
        try:
            assert ready.wait(timeout=5)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.1)
        finally:
            writer.commit()
        pending.result(timeout=5)
        assert writer.execute("SELECT COUNT(*) FROM playback_observations").fetchone() == (1,)


def test_interrupted_migration_rolls_back_playback_schema_and_keeps_old_rows():
    with closing(sqlite3.connect(":memory:")) as conn, conn:
        conn.execute("""CREATE TABLE plays (id INTEGER PRIMARY KEY, ts TEXT, track_uri TEXT,
                     track_name TEXT, artist_name TEXT, album_name TEXT, ms_played INTEGER, platform TEXT, skipped INTEGER, hash TEXT UNIQUE)""")
        conn.execute("INSERT INTO plays (id, ms_played, platform) VALUES (1, 0, 'spotify-api')")
        conn.execute("INSERT INTO plays (id, ts, ms_played) VALUES (2, 'now', 500)")
        conn.commit()
        conn.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_VIEW else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError):
            init_db(conn)
        conn.set_authorizer(None)
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'playback_observations'").fetchone()
        assert conn.execute("SELECT ms_played FROM plays ORDER BY id").fetchall() == [(0,), (500,)]
        init_db(conn)
        assert conn.execute("SELECT ms_played FROM listening_plays ORDER BY id").fetchall() == [(None,), (500,)]


def test_stale_response_from_different_track_does_not_create_a_false_session():
    with closing(sqlite3.connect(":memory:")) as conn:
        init_db(conn)
        cases = (
            sample(0, 0, changed_ms=BASE),
            sample(15, 15_000, changed_ms=BASE),
            sample(30, 1000, uri="spotify:track:stale", changed_ms=BASE - 1000),
            sample(45, 45_000, changed_ms=BASE),
            sample(60, 60_000, changed_ms=BASE),
        )
        for observation in cases:
            store_observation(conn, observation)
        assert conn.execute("SELECT track_uri, listened_ms FROM playback_sessions").fetchall() == [(TRACK, 30_000)]
        assert conn.execute("SELECT count(*) FROM playback_observations").fetchone() == (len(cases),)
        reconstruct(conn)
        assert conn.execute("SELECT track_uri, listened_ms FROM playback_sessions").fetchall() == [(TRACK, 30_000)]

def test_revised_classifier_proportions_pause_and_resume_and_keeps_seek_uncertain():
    from dataclasses import replace
    from playback_estimator import classify

    playing = sample(0, 20_000, changed_ms=BASE - 2_000)
    paused = sample(5, 22_000, "paused", changed_ms=BASE + 2_000)
    resumed = sample(30, 24_000, changed_ms=BASE + 28_000)
    for prior, current, expected in ((playing, paused, "partial_pause"), (paused, resumed, "partial_resume")):
        item = classify(replace(prior, interval_ms=30_000), current).before
        assert item.reason == expected and item.best == 2_000
        assert item.start < item.end and item.lower <= item.best <= item.upper

    seek = replace(resumed, progress_ms=90_000)
    result = classify(replace(paused, interval_ms=30_000), seek).before
    assert result.reason == "forward_seek_or_multiple_changes"
    assert result.best == 0 and result.upper == 25_000


def test_revised_short_track_head_and_natural_tail_preserve_attribution():
    from dataclasses import replace

    with closing(sqlite3.connect(":memory:")) as conn:
        init_db(conn)
        old = sample(0, 98_000, changed_ms=BASE - 10_000)
        new = sample(5, 3_000, uri="spotify:track:other", changed_ms=BASE + 2_000)
        ending = sample(10, 2_000, uri="spotify:track:last", changed_ms=BASE + 8_000)
        for item in (old, new, ending):
            store_observation(conn, item)
        rows = conn.execute("SELECT track_uri, listened_ms FROM playback_sessions ORDER BY id").fetchall()
        assert rows == [(TRACK, 2000), ("spotify:track:other", 3000), ("spotify:track:last", 2000)]
        assert conn.execute("SELECT SUM(best_ms) FROM playback_intervals").fetchone()[0] == 7000
        reconstruct(conn)
        assert conn.execute("SELECT track_uri, listened_ms FROM playback_sessions ORDER BY id").fetchall() == rows
        store_observation(conn, replace(ending, observed_ms=BASE + 15_000, progress_ms=7_000, response_ms=5000))
        assert conn.execute("SELECT SUM(listened_ms) FROM playback_sessions").fetchone()[0] == 7000


def test_revised_repeat_requires_boundary_evidence():
    from dataclasses import replace
    from playback_estimator import classify

    previous = sample(0, 96_000)
    repeated = replace(sample(5, 1_000, changed_ms=BASE + 4_000), repeat_mode="track")
    decision = classify(previous, repeated)
    assert decision.split and decision.before.best == 4_000 and decision.after.best == 1_000
    seeking = replace(previous, progress_ms=30_000)
    decision = classify(seeking, repeated)
    assert not decision.split and decision.before.best == 0

@pytest.mark.parametrize("archive_first", [True, False])
def test_late_history_with_continuous_next_track_and_archive_replaces_provisional_sources(tmp_path, archive_first):
    from dataclasses import replace

    with closing(sqlite3.connect(":memory:")) as conn:
        prepare_database(conn)
        next_uri = "spotify:track:following"
        for item in (
            replace(sample(0, 83_000, changed_ms=BASE - 83_000), interval_ms=5_000),
            replace(sample(5, 88_000, changed_ms=BASE - 83_000), interval_ms=5_000),
            replace(sample(10, 1000, uri=next_uri, changed_ms=BASE + 9_000), interval_ms=5_000),
            replace(sample(15, 6000, uri=next_uri, changed_ms=BASE + 9_000), interval_ms=5_000),
            replace(sample(20, 11000, uri=next_uri, changed_ms=BASE + 17_500), interval_ms=5_000),
        ):
            store_observation(conn, item)
        archive = archive_row(tmp_path / "history.json", "2026-01-01T00:00:09Z", 84_500)
        event = recent("2026-01-01T00:00:17.560Z")
        if archive_first:
            import_file_stats(conn, archive)
        assert store_events(conn, [event]) == 1
        assert conn.execute("SELECT count(*) FROM playback_links WHERE kind = 'session_recent'").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM listening_plays WHERE track_uri = ?", (TRACK,)).fetchone() == (1,)
        if not archive_first:
            import_file_stats(conn, archive)
        assert conn.execute("SELECT ms_played,duration_quality FROM listening_plays WHERE track_uri = ?", (TRACK,)).fetchall() == [(84_500,"recorded")]
        assert import_file_stats(conn, archive)["duplicates"] == 1
        assert store_events(conn, [event]) == 0
        assert conn.execute("SELECT count(*) FROM plays WHERE track_uri = ?", (TRACK,)).fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM playback_sessions WHERE track_uri = ?", (TRACK,)).fetchone() == (1,)


@pytest.mark.parametrize("marker_stall,second_event", [(True,False), (False,True)])
def test_late_history_does_not_link_clock_only_or_competing_events(marker_stall, second_event):
    from dataclasses import replace

    with closing(sqlite3.connect(":memory:")) as conn:
        prepare_database(conn)
        for item in (
            replace(sample(0, 83_000, changed_ms=BASE - 83_000), interval_ms=5_000),
            replace(sample(5, 88_000, changed_ms=BASE - 83_000), interval_ms=5_000),
            replace(sample(10, 1000, uri="spotify:track:following", changed_ms=BASE + 9_000), interval_ms=5_000),
            replace(sample(20, 2000 if marker_stall else 11000, uri="spotify:track:following", changed_ms=BASE + 17_500), interval_ms=5_000),
        ):
            store_observation(conn, item)
        events = [recent("2026-01-01T00:00:17.560Z")]
        if second_event:
            events.append(recent("2026-01-01T00:00:17.800Z"))
        store_events(conn, events)
        assert conn.execute("SELECT count(*) FROM playback_links WHERE kind = 'session_recent'").fetchone() == (0,)
        candidates = conn.execute("SELECT count(*) FROM playback_candidates WHERE kind = 'session_recent'").fetchone()[0]
        assert candidates == (0 if marker_stall else 2)
