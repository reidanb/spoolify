"""Per-account playback evidence, session reconstruction, and analytics projection."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from playback_estimator import Credit, classify, fresh

API_SOURCE = "spotify-api"
SAMPLER_SOURCE = "spotify-playback"
ESTIMATOR_VERSION = 2

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS playback_observations (
        observed_ms INTEGER PRIMARY KEY, state TEXT NOT NULL, device_id TEXT,
        track_uri TEXT, track_name TEXT, artist_name TEXT, album_name TEXT,
        progress_ms INTEGER, changed_ms INTEGER, track_length_ms INTEGER, interval_ms INTEGER NOT NULL, repeat_mode TEXT, response_ms INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS playback_intervals (
        start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, session_id INTEGER,
        lower_ms INTEGER NOT NULL, best_ms INTEGER NOT NULL, upper_ms INTEGER NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY (start_ms, end_ms)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_playback_interval_session ON playback_intervals(session_id)",
    """CREATE TABLE IF NOT EXISTS playback_sessions (
        id INTEGER PRIMARY KEY, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, end_bound_ms INTEGER,
        track_uri TEXT NOT NULL, track_name TEXT, artist_name TEXT, album_name TEXT,
        listened_ms INTEGER NOT NULL, estimator_version INTEGER NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS playback_links (
        kind TEXT NOT NULL, left_id INTEGER NOT NULL, right_id INTEGER NOT NULL,
        PRIMARY KEY (kind, left_id), UNIQUE (kind, right_id)
    )""",
    """CREATE TABLE IF NOT EXISTS playback_candidates (
        kind TEXT NOT NULL, left_id INTEGER NOT NULL, right_id INTEGER NOT NULL,
        PRIMARY KEY (kind, left_id, right_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_playback_candidate_right ON playback_candidates(kind, right_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_playback_active ON playback_sessions(closed) WHERE closed = 0",
    """CREATE TABLE IF NOT EXISTS archive_refresh (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        covered_until_ms INTEGER, last_import_ms INTEGER, last_reconciled_ms INTEGER, hidden_until_ms INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS playback_status (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_playback_track_uri ON plays(track_uri)",
    "CREATE INDEX IF NOT EXISTS idx_spotify_source ON plays(id) WHERE platform = 'spotify-api'",
    "CREATE INDEX IF NOT EXISTS idx_playback_session_track ON playback_sessions(track_uri, start_ms, end_ms)",
    """CREATE VIEW IF NOT EXISTS listening_plays AS
        SELECT p.id, p.ts, p.track_uri, p.track_name, p.artist_name, p.album_name,
               COALESCE(p.ms_played, NULLIF(s.listened_ms, 0), NULLIF(direct.listened_ms, 0)) AS ms_played,
               p.platform, p.skipped, p.hash,
               CASE WHEN p.platform IS NOT 'spotify-api' AND p.ms_played IS NOT NULL THEN 'recorded'
                    WHEN s.listened_ms > 0 OR direct.listened_ms > 0 THEN 'estimated' ELSE 'unknown' END AS duration_quality
          FROM plays p
          LEFT JOIN playback_links archived ON archived.kind = 'recent_archive' AND archived.right_id = p.id
          LEFT JOIN playback_links sampled ON sampled.kind = 'session_recent' AND sampled.right_id = COALESCE(archived.left_id, p.id)
          LEFT JOIN playback_sessions s ON s.id = sampled.left_id
          LEFT JOIN playback_links direct_link ON direct_link.kind = 'session_archive' AND direct_link.right_id = p.id
          LEFT JOIN playback_sessions direct ON direct.id = direct_link.left_id
         WHERE p.platform IS NOT 'spotify-api' OR NOT EXISTS (
               SELECT 1 FROM playback_candidates WHERE kind = 'recent_archive' AND left_id = p.id)
           AND NOT EXISTS (
               SELECT 1 FROM playback_links lr JOIN playback_links sa ON sa.left_id = lr.left_id
               WHERE lr.kind = 'session_recent' AND lr.right_id = p.id AND sa.kind = 'session_archive')
        UNION ALL
        SELECT -s.id, strftime('%Y-%m-%dT%H:%M:%fZ', s.end_ms / 1000.0, 'unixepoch'),
               s.track_uri, s.track_name, s.artist_name, s.album_name, NULLIF(s.listened_ms, 0),
               'spotify-playback', NULL, NULL, CASE WHEN s.listened_ms > 0 THEN 'estimated' ELSE 'unknown' END
          FROM playback_sessions s
         WHERE s.listened_ms > 0 AND NOT EXISTS (
               SELECT 1 FROM playback_candidates
               WHERE kind IN ('session_recent', 'session_archive') AND left_id = s.id)""",
)


@contextmanager
def savepoint(conn, name):
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        conn.execute(f"ROLLBACK TO {name}")
        raise
    finally:
        conn.execute(f"RELEASE {name}")


def initialize_playback(conn):
    known = {row[0] for row in conn.execute("""
        SELECT name FROM sqlite_schema WHERE name IN ('listening_plays', 'playback_intervals', 'archive_refresh')
    """)}
    if {"playback_intervals", "listening_plays", "archive_refresh"} <= known:
        return
    with savepoint(conn, "playback_schema"):
        conn.execute("DROP VIEW IF EXISTS listening_plays")
        for statement in SCHEMA:
            conn.execute(statement)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(playback_observations)")}
        if "repeat_mode" not in columns:
            conn.execute("ALTER TABLE playback_observations ADD COLUMN repeat_mode TEXT")
        if "response_ms" not in columns:
            conn.execute("ALTER TABLE playback_observations ADD COLUMN response_ms INTEGER NOT NULL DEFAULT 0")
        if "listening_plays" not in known:
            conn.execute("DROP TRIGGER IF EXISTS spotify_archive_replaces_api_play")
            conn.execute("DROP INDEX IF EXISTS idx_spotify_match")
            conn.execute("UPDATE plays SET ms_played = NULL, skipped = NULL WHERE platform = 'spotify-api'")
        conn.execute("""
            INSERT OR IGNORE INTO archive_refresh(id, covered_until_ms)
            SELECT 1, MAX(unixepoch(ts)*1000) FROM plays
            WHERE platform IS NOT 'spotify-api' AND ts GLOB '????-??-??T*'
        """)
        reconcile(conn)


def set_status(conn, **values):
    conn.executemany("""
        INSERT INTO playback_status (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    """, ((key, str(value)) for key, value in values.items()))


def get_status(conn):
    values = dict(conn.execute("SELECT key, value FROM playback_status"))
    for key in ("last_recent_success", "last_playback_success", "heartbeat", "rate_limited_until", "gaps", "unresolved_matches"):
        if key in values:
            values[key] = int(values[key])
    if "heartbeat" in values:
        values["worker_health"] = "stale" if utc_ms() - values["heartbeat"] > 90000 else values.get("worker_state", "starting")
    return values


def match_candidates(conn, kind, candidates):
    """Use only pairs with exactly one candidate on both sides."""
    conn.execute(f"INSERT INTO playback_candidates SELECT ?, left_id, right_id FROM ({candidates})", (kind,))
    conn.execute("""
        INSERT INTO playback_links
        WITH counted AS (
            SELECT left_id, right_id, count(*) OVER (PARTITION BY left_id) AS left_count,
                   count(*) OVER (PARTITION BY right_id) AS right_count FROM playback_candidates WHERE kind = ?
        )
        SELECT ?, left_id, right_id FROM counted WHERE left_count = 1 AND right_count = 1
    """, (kind, kind))
    return conn.execute("""
        SELECT count(*) FROM playback_candidates c WHERE c.kind = ?
        AND NOT EXISTS (SELECT 1 FROM playback_links l
                        WHERE l.kind = c.kind AND l.left_id = c.left_id AND l.right_id = c.right_id)
    """, (kind,)).fetchone()[0]


def reconcile(conn):
    conn.execute("DELETE FROM playback_links")
    conn.execute("DELETE FROM playback_candidates")
    unresolved = match_candidates(conn, "recent_archive", """
        SELECT recent.id AS left_id, archive.id AS right_id
        FROM plays recent JOIN plays archive ON archive.track_uri = recent.track_uri
             AND strftime('%s', archive.ts) = strftime('%s', recent.ts)
        WHERE recent.platform = 'spotify-api' AND archive.platform IS NOT 'spotify-api'
          AND archive.ts GLOB '????-??-??T*'
    """)
    unresolved += match_candidates(conn, "session_recent", """
        SELECT s.id AS left_id, p.id AS right_id
        FROM playback_sessions s JOIN plays p ON p.track_uri = s.track_uri
            AND (julianday(p.ts) - 2440587.5) * 86400000 BETWEEN s.start_ms - 1 AND COALESCE(s.end_bound_ms, s.end_ms + 5000)
        WHERE p.platform = 'spotify-api' AND s.closed = 1
        UNION
        SELECT s.id, p.id
        FROM playback_sessions s
        JOIN playback_observations tail ON tail.observed_ms = s.end_ms
        JOIN playback_observations head ON head.observed_ms = s.end_bound_ms
        JOIN plays p ON p.track_uri = s.track_uri AND p.platform = 'spotify-api'
        WHERE s.closed = 1 AND tail.state = 'playing' AND head.state = 'playing'
          AND tail.track_uri = s.track_uri AND head.track_uri != tail.track_uri AND head.device_id = tail.device_id
          AND head.changed_ms BETWEEN tail.observed_ms AND head.observed_ms
          AND abs(head.progress_ms - (head.observed_ms - head.changed_ms)) <= 1500
          AND head.observed_ms - tail.observed_ms <= tail.interval_ms * 1.5 + 3000
          AND tail.track_length_ms - tail.progress_ms BETWEEN 0 AND tail.interval_ms * 2 + 3000
          AND head.progress_ms BETWEEN 0 AND head.observed_ms - tail.observed_ms + 1500
          AND (julianday(p.ts) - 2440587.5) * 86400000 BETWEEN head.observed_ms
              AND head.observed_ms + min(18000, head.interval_ms * 3 + 3000)
          AND EXISTS (
              SELECT 1 FROM playback_observations marker
              WHERE marker.observed_ms BETWEEN head.observed_ms + 1 AND head.observed_ms + min(18000, head.interval_ms * 3 + 3000)
                AND marker.state = 'playing' AND marker.track_uri = head.track_uri AND marker.device_id = head.device_id
                AND marker.changed_ms > head.changed_ms AND marker.changed_ms BETWEEN head.observed_ms AND marker.observed_ms
                AND abs((julianday(p.ts) - 2440587.5) * 86400000 - marker.changed_ms) <= 1000
                AND abs((marker.progress_ms - head.progress_ms) - (marker.observed_ms - head.observed_ms)) <= 1500
                AND NOT EXISTS (
                    SELECT 1 FROM playback_observations interruption
                    WHERE interruption.observed_ms > head.observed_ms AND interruption.observed_ms < marker.observed_ms
                      AND (interruption.state != 'playing' OR interruption.track_uri IS NOT head.track_uri
                           OR interruption.device_id IS NOT head.device_id)
                )
          )
    """)
    unresolved += match_candidates(conn, "session_archive", """
        SELECT s.id AS left_id, p.id AS right_id
        FROM playback_sessions s JOIN plays p ON p.track_uri = s.track_uri
             AND strftime('%s', p.ts) BETWEEN CAST(s.end_ms / 1000 AS TEXT)
                 AND CAST(COALESCE(s.end_bound_ms, s.end_ms) / 1000 AS TEXT)
        WHERE s.closed = 1 AND p.platform IS NOT 'spotify-api' AND p.ts GLOB '????-??-??T*'
          AND NOT EXISTS (
              SELECT 1 FROM playback_candidates sr JOIN playback_candidates ra ON ra.left_id = sr.right_id
              WHERE sr.kind = 'session_recent' AND sr.left_id = s.id AND ra.kind = 'recent_archive'
          )
          AND NOT EXISTS (SELECT 1 FROM playback_candidates WHERE kind = 'recent_archive' AND right_id = p.id)
    """)
    set_status(conn, unresolved_matches=unresolved)


@dataclass(frozen=True)
class Observation:
    observed_ms: int
    state: str
    interval_ms: int
    device_id: str | None = None
    track_uri: str | None = None
    track_name: str | None = None
    artist_name: str | None = None
    album_name: str | None = None
    progress_ms: int | None = None
    changed_ms: int | None = None
    track_length_ms: int | None = None
    repeat_mode: str | None = None
    response_ms: int = 0

    @classmethod
    def from_response(cls, now, payload, interval_ms):
        if not payload:
            return cls(now, "idle", interval_ms)
        track = payload.get("item") or {}
        uri = (track.get("linked_from") or {}).get("uri") or track.get("uri") or ""
        progress = payload.get("progress_ms")
        device = (payload.get("device") or {}).get("id")
        changed = payload.get("timestamp")
        if not uri.startswith("spotify:track:") or type(progress) is not int or progress < 0 or not device:
            return cls(now, "unavailable", interval_ms)
        artists = track.get("artists") or []
        return cls(now, "playing" if payload.get("is_playing") else "paused", interval_ms, device, uri,
                   track.get("name"), artists[0].get("name") if artists else None,
                   (track.get("album") or {}).get("name"), progress, changed if type(changed) is int else None,
                   track.get("duration_ms"), payload.get("repeat_state"))


OBS_COLUMNS = ("observed_ms, state, interval_ms, device_id, track_uri, track_name, artist_name, album_name, "
               "progress_ms, changed_ms, track_length_ms, repeat_mode, response_ms")


def discontinuity(previous, current):
    elapsed = current.observed_ms - previous.observed_ms
    if elapsed <= 0 or elapsed > previous.interval_ms * 1.5 + 3000:
        return True, 0
    if previous.track_uri != current.track_uri or previous.device_id != current.device_id or current.state not in ("playing", "paused"):
        return True, 0
    if previous.changed_ms is not None and current.changed_ms is not None and current.changed_ms < previous.changed_ms:
        return False, 0
    delta = current.progress_ms - previous.progress_ms
    # A paused position can stay fixed or be moved by a seek. Never accrue time across a pause.
    if delta < -1000:
        repeat = (previous.track_length_ms is not None and previous.track_length_ms - previous.progress_ms <= elapsed + 3000
                  and current.progress_ms <= elapsed + 3000 and previous.state == current.state == "playing")
        return repeat, 0
    if delta > elapsed + 3000:
        return False, 0
    if current.state == "playing" and previous.state == "playing":
        if delta < elapsed - max(3000, elapsed // 3):
            return False, 0
        return False, min(elapsed, max(0, delta))
    if previous.state != current.state and current.changed_ms is not None:
        if previous.observed_ms < current.changed_ms <= current.observed_ms:
            active_elapsed = (current.changed_ms - previous.observed_ms if previous.state == "playing"
                              else current.observed_ms - current.changed_ms)
            if 0 < delta <= active_elapsed + 1000:
                return False, min(delta, active_elapsed)
    return False, 0


def apply_observation_v1(conn, previous, current):
    active = conn.execute("SELECT id, end_ms FROM playback_sessions WHERE closed = 0").fetchone()
    if current.state == "gap":
        return None
    if active is not None and current.state in ("playing", "paused"):
        anchor = previous
        if previous is None or previous.observed_ms != active[1]:
            row = conn.execute(f"SELECT {OBS_COLUMNS} FROM playback_observations WHERE observed_ms = ?", (active[1],)).fetchone()
            anchor = Observation(*row) if row else None

        if anchor and anchor.changed_ms is not None and current.changed_ms is not None:
            if current.changed_ms < anchor.changed_ms:
                # Keep the raw sample for replay, but don't move the session's trusted anchor.
                return None
            if (anchor is not previous and anchor.track_uri == current.track_uri and anchor.device_id == current.device_id
                    and anchor.changed_ms == current.changed_ms and current.progress_ms >= anchor.progress_ms):
                conn.execute("UPDATE playback_sessions SET end_ms = ? WHERE id = ?", (current.observed_ms, active[0]))
                return None
        if anchor is not previous:
            previous = None  # Continuity across the unsampled interval is unknown.
    if active is not None and previous is not None and previous.state in ("playing", "paused"):
        split, credit = discontinuity(previous, current)
        if not split:
            conn.execute("UPDATE playback_sessions SET end_ms = ?, listened_ms = listened_ms + ? WHERE id = ?",
                         (current.observed_ms, credit, active[0]))
            return None
    if active is not None:
        bounded = (
            previous is not None and previous.state in ("playing", "paused")
            and current.state in ("playing", "paused", "idle")
            and current.observed_ms - previous.observed_ms <= previous.interval_ms * 1.5 + 3000
        )
        conn.execute("UPDATE playback_sessions SET closed = 1, end_bound_ms = ? WHERE id = ?",
                     (current.observed_ms if bounded else None, active[0]))
    if current.state == "playing":
        conn.execute("""
            INSERT INTO playback_sessions
            (id, start_ms, end_ms, track_uri, track_name, artist_name, album_name, listened_ms, estimator_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        """, (current.observed_ms, current.observed_ms, current.observed_ms, current.track_uri,
              current.track_name, current.artist_name, current.album_name, 1))
    return active[0] if active is not None else None


def store_credit(conn, credit, session_id=None):
    if credit is None or credit.start >= credit.end:
        return
    conn.execute("""
        INSERT INTO playback_intervals VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (credit.start, credit.end, session_id, credit.lower, credit.best, credit.upper, credit.reason))


def apply_observation(conn, previous, current):
    active = conn.execute("SELECT id, end_ms FROM playback_sessions WHERE closed = 0").fetchone()
    before_gap = False
    if previous:
        before_gap = previous.state in ("gap", "unavailable") or current.state in ("gap", "unavailable") or not fresh(previous, current)
        if before_gap:
            store_credit(conn, Credit(previous.observed_ms, current.observed_ms, 0, 0, 0, "unobserved"))
    if current.state in ("gap", "unavailable"):
        return None

    if active and current.state in ("playing", "paused"):
        if previous is None or previous.observed_ms != active[1]:
            row = conn.execute(f"SELECT {OBS_COLUMNS} FROM playback_observations WHERE observed_ms = ?", (active[1],)).fetchone()
            anchor = Observation(*row) if row else None
        else:
            anchor = previous
        if anchor and anchor.changed_ms is not None and current.changed_ms is not None:
            if current.changed_ms < anchor.changed_ms:
                if previous and not before_gap:
                    store_credit(conn, Credit(previous.observed_ms, current.observed_ms, 0, 0, 0, "stale_response"))
                return None
            if ((anchor is not previous or before_gap) and anchor.track_uri == current.track_uri
                    and anchor.device_id == current.device_id and anchor.changed_ms == current.changed_ms
                    and current.progress_ms >= anchor.progress_ms):
                if previous and not before_gap:
                    store_credit(conn, Credit(previous.observed_ms, current.observed_ms, 0, 0, 0, "untrusted_anchor"))
                conn.execute("UPDATE playback_sessions SET end_ms = ? WHERE id = ?", (current.observed_ms, active[0]))
                return None
        if anchor is not previous:
            if previous and not before_gap:
                store_credit(conn, Credit(previous.observed_ms, current.observed_ms, 0, 0, 0, "untrusted_anchor"))
            previous = None

    decision = classify(previous, current) if previous and not before_gap else None
    if decision and decision.split:
        cursor = previous.observed_ms
        for span in (decision.before, decision.after):
            if span:
                store_credit(conn, Credit(cursor, span.start, 0, 0, 0, "unattributed_transition"))
                cursor = span.end
        store_credit(conn, Credit(cursor, current.observed_ms, 0, 0, 0, "unattributed_transition"))
    credit = decision.before if decision else None
    if active and decision and not decision.split:
        store_credit(conn, credit, active[0])
        conn.execute("UPDATE playback_sessions SET end_ms = ?, listened_ms = listened_ms + ? WHERE id = ?",
                     (current.observed_ms, credit.best if credit else 0, active[0]))
        return None

    if active:
        store_credit(conn, credit, active[0])
        bounded = (previous and not before_gap and previous.state in ("playing", "paused")
                   and current.state in ("playing", "paused", "idle"))
        conn.execute("""UPDATE playback_sessions
                        SET closed = 1, end_bound_ms = ?, listened_ms = listened_ms + ? WHERE id = ?""",
                     (current.observed_ms if bounded else None, credit.best if credit else 0, active[0]))
    if current.state == "playing":
        head = decision.after if decision else None
        if not active and not head and decision and not decision.split:
            head = decision.before
        conn.execute("""
            INSERT INTO playback_sessions
            (id, start_ms, end_ms, track_uri, track_name, artist_name, album_name, listened_ms, estimator_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (current.observed_ms, head.start if head and head.best else current.observed_ms, current.observed_ms,
              current.track_uri, current.track_name, current.artist_name, current.album_name, head.best if head else 0, ESTIMATOR_VERSION))
        store_credit(conn, head, current.observed_ms)
    return active[0] if active else None


def store_observation(conn, current, *, version=ESTIMATOR_VERSION):
    with savepoint(conn, "playback_sample"):
        conn.execute("UPDATE playback_status SET value = value WHERE 0")
        row = conn.execute(f"SELECT {OBS_COLUMNS} FROM playback_observations ORDER BY observed_ms DESC LIMIT 1").fetchone()
        previous = Observation(*row) if row else None
        if previous is not None and current.observed_ms <= previous.observed_ms:
            return
        conn.execute(f"INSERT INTO playback_observations ({OBS_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     tuple(getattr(current, field) for field in OBS_COLUMNS.split(", ")))
        estimator = apply_observation_v1 if version == 1 else apply_observation
        closed = estimator(conn, previous, current)
        if previous and previous.state != "gap" and (
            current.state == "gap" or current.observed_ms - previous.observed_ms > previous.interval_ms * 1.5 + 3000
        ):
            conn.execute("""
                INSERT INTO playback_status VALUES ('gaps', '1')
                ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1
            """)
        match_at_close = closed is not None and conn.execute("""
            SELECT 1 FROM playback_sessions s JOIN plays p ON p.track_uri = s.track_uri
            WHERE s.id = ? AND (julianday(p.ts) - 2440587.5) * 86400000
                BETWEEN s.start_ms - 1000 AND COALESCE(s.end_bound_ms, s.end_ms + 5000)
            LIMIT 1
        """, (closed,)).fetchone()
        late_marker = (previous and current.state == "playing" and current.changed_ms is not None
                       and current.changed_ms != previous.changed_ms and conn.execute("""
                           SELECT 1 FROM plays WHERE platform = 'spotify-api'
                           AND abs((julianday(ts) - 2440587.5) * 86400000 - ?) <= 1000 LIMIT 1
                       """, (current.changed_ms,)).fetchone())
        if match_at_close or late_marker:
            reconcile(conn)


def reconstruct(conn, *, version=ESTIMATOR_VERSION):
    """Recompute derived data from preserved samples in deterministic order."""
    with savepoint(conn, "playback_rebuild"):
        conn.execute("DELETE FROM playback_intervals")
        conn.execute("DELETE FROM playback_sessions")
        estimator = apply_observation_v1 if version == 1 else apply_observation
        previous = None
        for row in conn.execute(f"SELECT {OBS_COLUMNS} FROM playback_observations ORDER BY observed_ms"):
            current = Observation(*row)
            estimator(conn, previous, current)
            previous = current
        reconcile(conn)


def duration_breakdown(conn, start=None, end=None):
    values = conn.execute("""
        SELECT COALESCE(SUM(CASE WHEN duration_quality = 'recorded' THEN ms_played END), 0),
               COALESCE(SUM(CASE WHEN duration_quality = 'estimated' THEN ms_played END), 0),
               COUNT(CASE WHEN duration_quality = 'unknown' THEN 1 END)
        FROM listening_plays
        WHERE (? IS NULL OR substr(ts, 1, 7) >= ?) AND (? IS NULL OR substr(ts, 1, 7) <= ?)
    """, (start, start, end, end)).fetchone()
    return dict(zip(("recorded_ms", "estimated_ms", "unknown_plays"), values))


def duration_uncertainty(conn, start=None, end=None):
    row = conn.execute("""
        WITH estimated AS (
            SELECT CASE WHEN p.id < 0 THEN -p.id ELSE COALESCE(sampled.left_id, direct.left_id) END AS session_id
              FROM listening_plays p
              LEFT JOIN playback_links archived ON archived.kind = 'recent_archive' AND archived.right_id = p.id
              LEFT JOIN playback_links sampled ON sampled.kind = 'session_recent' AND sampled.right_id = COALESCE(archived.left_id, p.id)
              LEFT JOIN playback_links direct ON direct.kind = 'session_archive' AND direct.right_id = p.id
             WHERE p.duration_quality = 'estimated'
               AND (? IS NULL OR substr(p.ts, 1, 7) >= ?) AND (? IS NULL OR substr(p.ts, 1, 7) <= ?)
        )
        SELECT COALESCE(SUM(i.lower_ms),0), COALESCE(SUM(i.best_ms),0), COALESCE(SUM(i.upper_ms),0)
          FROM estimated e JOIN playback_intervals i ON i.session_id = e.session_id
    """, (start, start, end, end)).fetchone()
    gaps = conn.execute("""
        SELECT COALESCE(SUM(end_ms-start_ms), 0)
        FROM playback_intervals WHERE session_id IS NULL
          AND (? IS NULL OR strftime('%Y-%m', end_ms / 1000, 'unixepoch') >= ?)
          AND (? IS NULL OR strftime('%Y-%m', end_ms / 1000, 'unixepoch') <= ?)
    """, (start, start, end, end)).fetchone()[0]
    return dict(zip(("lower_ms", "best_ms", "upper_ms", "unobserved_ms"), (*row, gaps)))


def utc_ms():
    return int(datetime.now(timezone.utc).timestamp() * 1000)
