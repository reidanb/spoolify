
import re
import sqlite3
import os

from playback import initialize_playback

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DATA_DIR = os.environ.get("SPOOLIFY_DATA_DIR", "data")

_USERNAME_RE = re.compile(r'^[a-zA-Z0-9_.\-]{1,64}$')


def _safe_username(username: str) -> str:
    """
    Validate a name used to locate a user's data directory. This is deliberately more
    permissive than the policy for new accounts (auth.validate_new_username) so that
    existing accounts keep working, but it never allows '.' or '..'.
    """
    if not isinstance(username, str) or not _USERNAME_RE.match(username) or set(username) == {"."}:
        raise ValueError(f"Invalid username: {username!r}")
    return username


def get_db_path(username: str) -> str:
    safe = _safe_username(username)
    data_root = os.path.abspath(DATA_DIR)
    user_dir = os.path.join(data_root, safe)
    if os.path.dirname(os.path.abspath(user_dir)) != data_root:
        raise ValueError(f"Invalid username: {username!r}")
    os.makedirs(user_dir, exist_ok=True)
    return os.path.join(user_dir, "spoolify.db")


# Writers wait (rather than fail) while a backup briefly holds the database write locks.
BUSY_TIMEOUT_SECONDS = 30


def get_connection(username: str):
    return sqlite3.connect(get_db_path(username), timeout=BUSY_TIMEOUT_SECONDS)


def list_users() -> list:
    if not os.path.isdir(DATA_DIR):
        return []
    return sorted(
        d for d in os.listdir(DATA_DIR)
        if os.path.isfile(os.path.join(DATA_DIR, d, "spoolify.db"))
    )


def init_db(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS plays (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        track_uri TEXT,
        track_name TEXT,
        artist_name TEXT,
        album_name TEXT,
        ms_played INTEGER,
        platform TEXT,
        skipped INTEGER,
        hash TEXT UNIQUE
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_artist ON plays(artist_name);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_track ON plays(track_name);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON plays(ts);")
    initialize_playback(conn)
