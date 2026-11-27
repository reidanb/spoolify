"""Per-account archive coverage and reminder state."""

from playback import savepoint, utc_ms

DAY_MS = 86_400_000
REFRESH_MS = 120 * DAY_MS
SNOOZE_MS = 30 * DAY_MS


def record_archive_refresh(conn, covered_until_ms):
    if covered_until_ms is None:
        return
    now = utc_ms()
    with savepoint(conn, "record_archive_refresh"):
        conn.execute("""
            INSERT INTO archive_refresh (id, covered_until_ms, last_import_ms, last_reconciled_ms)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                hidden_until_ms = CASE WHEN excluded.covered_until_ms > COALESCE(covered_until_ms, 0)
                                       THEN NULL ELSE hidden_until_ms END,
                covered_until_ms = max(COALESCE(covered_until_ms, 0), excluded.covered_until_ms),
                last_import_ms = max(COALESCE(last_import_ms, 0), excluded.last_import_ms),
                last_reconciled_ms = max(COALESCE(last_reconciled_ms, 0), excluded.last_reconciled_ms)
        """, (covered_until_ms, now, now))


def archive_status(conn):
    row = conn.execute("""
        SELECT covered_until_ms, last_import_ms, last_reconciled_ms, hidden_until_ms FROM archive_refresh WHERE id = 1
    """).fetchone()
    coverage, last_import, last_reconciled, hidden = row or (None,) * 4
    first, last = conn.execute("""
        SELECT MIN(unixepoch(ts) * 1000), MAX(unixepoch(ts) * 1000)
        FROM listening_plays
        WHERE platform IN ('spotify-api', 'spotify-playback') OR duration_quality = 'estimated'
    """).fetchone()
    now = utc_ms()
    due = None if coverage is None else coverage + REFRESH_MS
    return {
        "covered_until_ms": coverage, "last_import_ms": last_import, "last_reconciled_ms": last_reconciled,
        "provisional_from_ms": first, "provisional_until_ms": last,
        "refresh_due_ms": due, "hidden_until_ms": hidden,
        "show_reminder": (due is None or now >= due) and (hidden is None or now >= hidden),
    }


def postpone_archive_reminder(conn, action):
    until = utc_ms() + {"snooze": SNOOZE_MS, "dismiss": REFRESH_MS}[action]
    with conn:
        conn.execute("""
            INSERT INTO archive_refresh(id, hidden_until_ms) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET hidden_until_ms = excluded.hidden_until_ms
        """, (until,))
    return archive_status(conn)
