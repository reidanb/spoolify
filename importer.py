import json
import hashlib
import re
from datetime import datetime

from archive_refresh import record_archive_refresh

from playback import API_SOURCE, SAMPLER_SOURCE, reconcile

# Spotify exports timestamps as e.g. "2023-06-01T10:00:00Z". Offsets and fractional
# seconds are accepted too; anything else cannot be placed in time by the analytics.
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$")
MAX_REJECTION_SAMPLES = 5
MAX_PLAY_DURATION_MS = 2**31 - 1
TEXT_FIELDS = (
    "spotify_track_uri", "master_metadata_track_name", "master_metadata_album_artist_name",
    "master_metadata_album_album_name", "platform",
)


class ImportFileError(Exception):
    """A file in an archive cannot be imported at all (not JSON, not a list, ...)."""

    def __init__(self, file_name, reason):
        super().__init__(f"{file_name}: {reason}")
        self.file_name = file_name
        self.reason = reason


def is_valid_timestamp(value):
    if not isinstance(value, str) or not _TS_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def generate_hash(entry):
    ts = entry.get("ts", "")
    track_uri = entry.get("spotify_track_uri", "")
    ms_played = str(entry.get("ms_played", ""))
    key = ts + track_uri + ms_played
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def load_history_file(path, file_name=None):
    """Read one streaming-history file, raising ImportFileError if it is unusable."""
    name = file_name or str(path).replace("\\", "/").rsplit("/", 1)[-1]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except UnicodeDecodeError:
        raise ImportFileError(name, "is not UTF-8 text")
    except json.JSONDecodeError as exc:
        raise ImportFileError(name, f"is not valid JSON (line {exc.lineno}, column {exc.colno})")
    except (RecursionError, ValueError):
        raise ImportFileError(name, "exceeds supported JSON nesting or number limits")
    except OSError as exc:
        raise ImportFileError(name, f"could not be read ({exc.strerror or exc})")
    if not isinstance(data, list):
        raise ImportFileError(name, f"must contain a JSON array of plays, found a JSON {type(data).__name__}")
    return data


def _entry_rejection(entry):
    """Return why an entry with a track URI cannot be imported, or None if it is valid."""
    if not is_valid_timestamp(entry.get("ts")):
        return f"invalid timestamp {entry.get('ts')!r}"
    for field in TEXT_FIELDS:
        value = entry.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            return f"{field} must be text"
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return f"{field} contains invalid Unicode"
    if entry.get("platform") in (API_SOURCE, SAMPLER_SOURCE):
        return "platform is reserved for Spotify sidecar evidence"
    return None


def import_file_stats(conn, path, *, update_archive=True):
    """Import one Spotify JSON file and return insertion statistics."""
    data = load_history_file(path)

    to_insert = []
    covered_until = None
    skipped_missing_track_uri = 0
    rejected_invalid = 0
    rejections = []
    for index, entry in enumerate(data):
        if not isinstance(entry, dict):
            reason = f"entry is a JSON {type(entry).__name__}, not an object"
        else:
            track_uri = entry.get("spotify_track_uri")
            if not track_uri:
                if entry.get("spotify_episode_uri") and is_valid_timestamp(entry.get("ts")):
                    stamp = round(datetime.fromisoformat(entry["ts"].replace("Z", "+00:00")).timestamp() * 1000)
                    covered_until = stamp if covered_until is None else max(covered_until, stamp)
                skipped_missing_track_uri += 1
                continue  # Ignore entries without spotify_track_uri (podcasts, audiobooks, video)
            reason = _entry_rejection(entry)
        if reason:
            rejected_invalid += 1
            if len(rejections) < MAX_REJECTION_SAMPLES:
                rejections.append({"index": index, "reason": reason})
            continue

        # Data cleanup
        ms_played = entry.get("ms_played")
        try:
            ms_played = int(ms_played) if ms_played is not None else None
        except (TypeError, ValueError, OverflowError):
            ms_played = None
        if ms_played is not None and not 0 <= ms_played <= MAX_PLAY_DURATION_MS:
            rejected_invalid += 1
            if len(rejections) < MAX_REJECTION_SAMPLES:
                rejections.append({"index": index, "reason": "ms_played is outside the supported range"})
            continue

        skipped = entry.get("skipped")
        if skipped in (1, True, "1", "true", "True"):
            skipped = 1
        elif skipped in (0, False, "0", "false", "False"):
            skipped = 0
        else:
            skipped = None
        row = (
            entry.get("ts"),
            track_uri,
            entry.get("master_metadata_track_name"),
            entry.get("master_metadata_album_artist_name"),
            entry.get("master_metadata_album_album_name"),
            ms_played,
            entry.get("platform"),
            skipped,
            generate_hash(entry)
        )
        to_insert.append(row)
        stamp = round(datetime.fromisoformat(entry["ts"].replace("Z", "+00:00")).timestamp() * 1000)
        covered_until = stamp if covered_until is None else max(covered_until, stamp)

    total_attempted = len(to_insert)
    with conn:
        cur = conn.cursor()

        result = cur.executemany("""
            INSERT OR IGNORE INTO plays
            (ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, to_insert)
        inserted = result.rowcount
        if inserted and conn.execute("""
            SELECT 1 FROM playback_sessions UNION ALL SELECT 1 FROM plays
            WHERE platform = 'spotify-api' LIMIT 1
        """).fetchone():
            reconcile(conn)
        if update_archive:
            record_archive_refresh(conn, covered_until)
        total_after = cur.execute("SELECT COUNT(*) FROM listening_plays").fetchone()[0]
    duplicates = total_attempted - inserted
    return {
        "inserted": inserted,
        "duplicates": duplicates,
        "total_rows": total_after,
        "attempted": total_attempted,
        "skipped_missing_track_uri": skipped_missing_track_uri,
        "rejected_invalid": rejected_invalid,
        "rejections": rejections,
        "covered_until_ms": covered_until,
    }

def import_file(conn, path, *, update_archive=True):
    stats = import_file_stats(conn, path, update_archive=update_archive)
    print(f"Inserted: {stats['inserted']}")
    print(f"Duplicates skipped: {stats['duplicates']}")
    if stats["rejected_invalid"]:
        print(f"Invalid entries skipped: {stats['rejected_invalid']}")
        for sample in stats["rejections"]:
            print(f"  entry {sample['index']}: {sample['reason']}")
    print(f"Total rows in database: {stats['total_rows']}")

    return stats
