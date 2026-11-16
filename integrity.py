"""
Detection and explicit repair of stored plays whose timestamps cannot be used.

Imports now reject such records, but databases created by earlier versions may still
contain them. Nothing here changes data unless asked to: `find_invalid_timestamp_rows`
only reports; `quarantine_invalid_timestamps` moves the rows, in one transaction, into a
`plays_quarantine` table in the same database; `restore_quarantined` moves them back.
"""

from datetime import datetime, timezone

# A row's timestamp is usable when SQLite can interpret it as a date-time and it starts
# with the YYYY-MM-DDTHH:MM:SS shape the analytics slice with substr(). Time-based
# analytics only consider usable rows; everything else is reported (and, on request,
# quarantined) here.
VALID_TS_SQL = (
    "(julianday(ts) IS NOT NULL"
    " AND ts GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*')"
)
INVALID_TS_SQL = f"(NOT {VALID_TS_SQL})"

_PLAY_COLUMNS = "id, ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash"


def count_invalid_timestamp_rows(conn) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM plays WHERE {INVALID_TS_SQL}").fetchone()[0]


def find_invalid_timestamp_rows(conn, limit=None):
    sql = f"SELECT id, ts, track_name, artist_name FROM plays WHERE {INVALID_TS_SQL} ORDER BY id"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return [
        {"id": row[0], "ts": row[1], "track": row[2], "artist": row[3]}
        for row in conn.execute(sql)
    ]


def _ensure_quarantine_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS plays_quarantine (
            id INTEGER PRIMARY KEY,
            ts TEXT, track_uri TEXT, track_name TEXT, artist_name TEXT, album_name TEXT,
            ms_played INTEGER, platform TEXT, skipped INTEGER, hash TEXT,
            quarantined_at TEXT NOT NULL,
            reason TEXT NOT NULL
        )
    """)


def quarantine_invalid_timestamps(conn) -> int:
    """Move unusable rows out of `plays` (keeping their ids and hashes). Returns the count."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        _ensure_quarantine_table(conn)
        moved = conn.execute(
            f"INSERT INTO plays_quarantine ({_PLAY_COLUMNS}, quarantined_at, reason) "
            f"SELECT {_PLAY_COLUMNS}, ?, 'invalid timestamp' FROM plays WHERE {INVALID_TS_SQL}",
            (now,),
        ).rowcount
        deleted = conn.execute(f"DELETE FROM plays WHERE {INVALID_TS_SQL}").rowcount
        if moved != deleted:
            raise RuntimeError(f"quarantine mismatch: copied {moved} rows but removed {deleted}")
    return moved


def restore_quarantined(conn) -> dict:
    """Move every quarantined row back into `plays`, keeping ids. Returns counts."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plays_quarantine'"
    ).fetchone()
    if not exists:
        return {"restored": 0, "conflicts": 0}
    with conn:
        total = conn.execute("SELECT COUNT(*) FROM plays_quarantine").fetchone()[0]
        restored = conn.execute(
            f"INSERT OR IGNORE INTO plays ({_PLAY_COLUMNS}) SELECT {_PLAY_COLUMNS} FROM plays_quarantine"
        ).rowcount
        # Rows that could not go back (an id or hash now in use) stay quarantined.
        conn.execute("DELETE FROM plays_quarantine WHERE id IN (SELECT id FROM plays) "
                     "AND hash IS (SELECT hash FROM plays WHERE plays.id = plays_quarantine.id)")
    return {"restored": restored, "conflicts": total - restored}


def quarantined_count(conn) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plays_quarantine'"
    ).fetchone()
    return conn.execute("SELECT COUNT(*) FROM plays_quarantine").fetchone()[0] if exists else 0
