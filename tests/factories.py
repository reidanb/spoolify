"""
Test data builders: Spotify Extended Streaming History entries and ZIP archives.

Everything here is synthetic and built in memory; no real listening history is used.
"""

import io
import json
import struct
import zipfile

DEFAULT_PASSWORD = "correct horse battery"


def entry(ts, uri="spotify:track:0000000000000000000001", track="Song A",
          artist="Artist A", album="Album A", ms_played=180_000,
          platform="android", skipped=False, **extra):
    """One Extended Streaming History audio entry, shaped like Spotify's export."""
    data = {
        "ts": ts,
        "username": "spotify-user",
        "platform": platform,
        "ms_played": ms_played,
        "conn_country": "GB",
        "master_metadata_track_name": track,
        "master_metadata_album_artist_name": artist,
        "master_metadata_album_album_name": album,
        "spotify_track_uri": uri,
        "episode_name": None,
        "spotify_episode_uri": None,
        "reason_start": "trackdone",
        "reason_end": "trackdone",
        "shuffle": False,
        "skipped": skipped,
        "offline": False,
    }
    data.update(extra)
    return data


def sample_history():
    """
    A small two-year history with known aggregates (timestamps are UTC, as exported):
      - 2023: Artist A 3 x 4 min, Artist B 1 x 2 min (skipped), plus one podcast entry
              without a track URI, which the importer skips
      - 2024: Artist B 2 x 6 min
    Totals: 6 importable plays, 26 minutes; Artist B 14 min, Artist A 12 min.
    """
    return {
        "Spotify Extended Streaming History/Streaming_History_Audio_2023.json": [
            entry("2023-03-01T08:00:00Z", uri="spotify:track:a1", track="Morning Song", ms_played=240_000),
            entry("2023-03-02T08:00:00Z", uri="spotify:track:a1", track="Morning Song", ms_played=240_000),
            entry("2023-07-15T20:30:00Z", uri="spotify:track:a2", track="Evening Song", ms_played=240_000),
            entry("2023-07-16T13:00:00Z", uri="spotify:track:b1", track="Afternoon Song",
                  artist="Artist B", album="Album B", ms_played=120_000, skipped=True),
            entry("2023-08-01T12:00:00Z", uri=None, track=None, artist=None, album=None,
                  ms_played=1_800_000, episode_name="A Podcast", spotify_episode_uri="spotify:episode:p1"),
        ],
        "Spotify Extended Streaming History/Streaming_History_Audio_2024.json": [
            entry("2024-02-10T21:00:00Z", uri="spotify:track:b2", track="Night Song",
                  artist="Artist B", album="Album B", ms_played=360_000),
            entry("2024-02-11T21:00:00Z", uri="spotify:track:b2", track="Night Song",
                  artist="Artist B", album="Album B", ms_played=360_000),
        ],
    }


SAMPLE_IMPORTABLE_ROWS = 6
SAMPLE_PODCAST_ROWS = 1


def build_zip(files, compression=zipfile.ZIP_DEFLATED):
    """Build a ZIP in memory. Values may be bytes, str, or JSON-serialisable objects."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, content in files.items():
            if not isinstance(content, (bytes, str)):
                content = json.dumps(content)
            zf.writestr(name, content)
    return buf.getvalue()


def build_zip_raw(entries):
    """Build a ZIP from (ZipInfo, bytes) pairs, for crafting unusual entry metadata."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for info, content in entries:
            zf.writestr(info, content)
    return buf.getvalue()


def symlink_entry(name, target):
    info = zipfile.ZipInfo(name)
    info.create_system = 3  # Unix
    info.external_attr = (0o120777 << 16)
    return info, target.encode()


def mark_first_entry_encrypted(zip_bytes):
    """
    Set the 'encrypted' general-purpose flag on the first entry of a ZIP (the payload
    itself stays plain). zipfile resets flag_bits when writing, so patch the bytes.
    """
    data = bytearray(zip_bytes)
    local = data.find(b"PK\x03\x04")       # local header: flags at offset 6
    central = data.find(b"PK\x01\x02")     # central directory: flags at offset 8
    data[local + 6] |= 0x1
    data[central + 8] |= 0x1
    return bytes(data)


def understate_uncompressed_size(zip_bytes, real_size, claimed_size):
    """
    Rewrite the uncompressed-size fields of a single-entry ZIP so the headers claim
    `claimed_size` while the deflate stream really expands to `real_size`.
    Simulates a crafted archive that lies about its decompressed size.
    """
    data = bytearray(zip_bytes)
    real = struct.pack("<I", real_size)
    claimed = struct.pack("<I", claimed_size)
    # Local file header: signature PK\x03\x04, uncompressed size at offset 22.
    local = data.find(b"PK\x03\x04")
    assert data[local + 22:local + 26] == real
    data[local + 22:local + 26] = claimed
    # Central directory header: signature PK\x01\x02, uncompressed size at offset 24.
    central = data.find(b"PK\x01\x02")
    assert data[central + 24:central + 28] == real
    data[central + 24:central + 28] = claimed
    return bytes(data)


def zip_upload(content, filename="my_spotify_data.zip"):
    """`files=` argument for TestClient multipart uploads."""
    return {"file": (filename, content, "application/zip")}
