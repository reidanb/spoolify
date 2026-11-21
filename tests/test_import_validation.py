"""
Import validation and data-integrity tests (C-09, C-19).

- Records with unusable timestamps (or that are not objects) are skipped and reported;
  valid records are stored exactly as before, so deduplication hashes are unchanged.
- Files that are not UTF-8 JSON arrays stop the whole import before anything is written.
- macOS archive debris (__MACOSX/, '._*') is ignored.
- Rows with bad timestamps already in a database are never changed silently: analytics
  keep working and report them, and an explicit, reversible repair command exists.
"""

import hashlib
import json
import sqlite3
import sys

import pytest

import entrypoint
import integrity
from factories import SAMPLE_IMPORTABLE_ROWS, entry, sample_history
from importer import ImportFileError, import_file_stats, is_valid_timestamp, load_history_file

APPLEDOUBLE = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \xff\xfe"


class TestTimestampRule:
    @pytest.mark.parametrize("value", [
        "2023-06-01T10:00:00Z",
        "2023-06-01T10:00:00.123Z",
        "2023-06-01T10:00:00+01:00",
        "2024-02-29T23:59:59Z",
    ])
    def test_accepted(self, value):
        assert is_valid_timestamp(value)

    @pytest.mark.parametrize("value", [
        None, "", 1685613600, "not-a-timestamp", "2023-06-01", "2023-06-01 10:00:00Z",
        "2023-13-01T10:00:00Z", "2023-02-30T10:00:00Z", "2023-06-01T25:00:00Z", "2023-06-01T10:00:00",
        "2023-06-01T10:00:00Zjunk",
    ])
    def test_rejected(self, value):
        assert not is_valid_timestamp(value)

    def test_everything_the_importer_accepts_is_usable_by_the_analytics(self):
        conn = sqlite3.connect(":memory:")
        for value in ("2023-06-01T10:00:00Z", "2023-06-01T10:00:00.123Z", "2023-06-01T10:00:00+01:00"):
            assert conn.execute(f"SELECT {integrity.VALID_TS_SQL} FROM (SELECT ? AS ts)", (value,)).fetchone()[0] == 1


class TestRecordValidation:
    def _import(self, tmp_path, entries):
        conn = sqlite3.connect(":memory:")
        import db
        db.init_db(conn)
        path = tmp_path / "history.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        return conn, import_file_stats(conn, str(path))

    def test_invalid_records_are_skipped_and_reported(self, tmp_path):
        entries = [
            entry("2023-06-01T10:00:00Z", uri="spotify:track:ok1"),
            entry(None, uri="spotify:track:null-ts"),
            "a string, not a play",
            entry("garbage", uri="spotify:track:bad-ts"),
            entry("2023-06-02T10:00:00Z", uri="spotify:track:ok2"),
            entry("garbage", uri=None),  # no track URI: counted as skipped, as before
        ]
        conn, stats = self._import(tmp_path, entries)
        assert stats["inserted"] == 2
        assert stats["rejected_invalid"] == 3
        assert stats["skipped_missing_track_uri"] == 1
        assert [r["index"] for r in stats["rejections"]] == [1, 2, 3]
        assert "invalid timestamp None" in stats["rejections"][0]["reason"]
        assert "not an object" in stats["rejections"][1]["reason"]
        assert conn.execute(f"SELECT COUNT(*) FROM plays WHERE {integrity.INVALID_TS_SQL}").fetchone()[0] == 0

    def test_unusable_sqlite_fields_are_reported_without_losing_valid_plays(self, tmp_path):
        valid = entry("2023-06-01T10:00:00Z")
        entries = [
            {**valid, "spotify_track_uri": ["unexpected"]},
            {**valid, "platform": "\ud800"},
            {**valid, "ms_played": 2**63},
            valid,
        ]
        conn, stats = self._import(tmp_path, entries)
        assert stats["inserted"] == 1
        assert stats["rejected_invalid"] == 3
        conn.close()

    def test_rejection_samples_are_capped(self, tmp_path):
        _, stats = self._import(tmp_path, [entry("bad", uri=f"spotify:track:{i}") for i in range(50)])
        assert stats["rejected_invalid"] == 50
        assert len(stats["rejections"]) == 5

    def test_valid_rows_are_stored_byte_for_byte(self, tmp_path):
        """Stored ts and hash are unchanged, so existing databases keep deduplicating."""
        item = entry("2023-06-01T10:00:00.500+01:00", uri="spotify:track:abc", ms_played=1234)
        conn, _ = self._import(tmp_path, [item])
        ts, stored_hash = conn.execute("SELECT ts, hash FROM plays").fetchone()
        assert ts == item["ts"]
        assert stored_hash == hashlib.sha256(f"{item['ts']}spotify:track:abc1234".encode()).hexdigest()


class TestFileValidation:
    @pytest.mark.parametrize("content,reason", [
        (APPLEDOUBLE, "is not UTF-8 text"),
        (b"[{\"ts\": ", "is not valid JSON (line 1"),
        (b'{"not": "a list"}', "must contain a JSON array of plays, found a JSON dict"),
        (b'"just a string"', "found a JSON str"),
    ])
    def test_unusable_files_are_identified(self, tmp_path, content, reason):
        path = tmp_path / "Streaming_History_Audio_2023.json"
        path.write_bytes(content)
        with pytest.raises(ImportFileError) as error:
            load_history_file(path)
        assert error.value.file_name == "Streaming_History_Audio_2023.json"
        assert reason in error.value.reason


def _upload(test_client, endpoint, files):
    from factories import build_zip, zip_upload
    return test_client.post(endpoint, files=zip_upload(build_zip(files)))


class TestArchiveImport:
    def test_one_unusable_file_stops_the_whole_import(self, signed_in, isolated_env):
        """C-09: the bad file is named and nothing at all is written."""
        alice = signed_in("alice")
        history = {**sample_history(), "extra/Unexpected.json": {"not": "a list"}}
        response = _upload(alice, "/onboarding/import-zip", history)
        assert response.status_code == 400
        assert "Nothing was imported" in response.json()["detail"]
        assert "Unexpected.json" in response.json()["detail"]
        assert alice.get("/stats").json()["data"]["overall"]["total_plays"] == 0
        assert [p for p in isolated_env.temp_dir.iterdir() if p.name.startswith("spoolify_zip")] == []

    def test_invalid_records_are_reported_per_file(self, signed_in):
        """C-09: a null or malformed ts no longer aborts the import."""
        alice = signed_in("alice")
        history = sample_history()
        history["extra/Streaming_History_Audio_bad.json"] = [
            entry(None, uri="spotify:track:null"), entry("not-a-timestamp", uri="spotify:track:bad"),
        ]
        response = _upload(alice, "/onboarding/import-zip", history)
        assert response.status_code == 200
        body = response.json()
        assert body["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS
        assert body["totals"]["rejected_invalid"] == 2
        bad = next(f for f in body["files"] if f["file"] == "Streaming_History_Audio_bad.json")
        assert bad["rejected_invalid"] == 2 and len(bad["rejections"]) == 2
        for path in ("/dashboard-summary", "/trends", "/api/wrapped", "/stats", "/hourly", "/monthly"):
            assert alice.get(path).status_code == 200, path

    def test_macos_metadata_is_ignored(self, signed_in):
        """C-19: re-zipped archives from macOS Finder import cleanly."""
        alice = signed_in("alice")
        history = {
            **sample_history(),
            "__MACOSX/Spotify Extended Streaming History/._Streaming_History_Audio_2023.json": APPLEDOUBLE,
            "Spotify Extended Streaming History/._Streaming_History_Audio_2024.json": APPLEDOUBLE,
        }
        validated = _upload(alice, "/onboarding/validate-archive-zip", history).json()
        assert validated["json_files_found"] == 2
        assert validated["unreadable_files"] == []
        response = _upload(alice, "/onboarding/import-zip", history)
        assert response.status_code == 200
        assert response.json()["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS

    def test_macos_metadata_is_ignored_on_path_import(self, signed_in, isolated_env):
        alice = signed_in("alice")
        export = isolated_env.import_base / "export"
        export.mkdir()
        for name, entries in sample_history().items():
            (export / name.rsplit("/", 1)[-1]).write_text(json.dumps(entries), encoding="utf-8")
        (export / "._Streaming_History_Audio_2023.json").write_bytes(APPLEDOUBLE)
        response = alice.post("/onboarding/import", json={"path": str(export)})
        assert response.status_code == 200
        assert response.json()["files_processed"] == 2

    def test_validation_reports_unusable_files_and_bad_timestamps(self, signed_in):
        alice = signed_in("alice")
        history = {
            **sample_history(),
            "extra/Broken.json": b"[{",
            "extra/Streaming_History_Audio_bad.json": [entry("nope", uri="spotify:track:x")],
        }
        body = _upload(alice, "/onboarding/validate-archive-zip", history).json()
        assert body["unreadable_files"] == [{"file": "Broken.json", "reason": "is not valid JSON (line 1, column 3)"}]
        assert body["entries_invalid_timestamp"] == 1
        assert any("Broken.json" in issue for issue in body["issues"])
        assert any("invalid timestamps" in issue for issue in body["issues"])

    def test_validation_handles_mixed_timezone_styles(self, signed_in):
        """Naive and offset timestamps in one archive used to raise TypeError (C-19)."""
        alice = signed_in("alice")
        history = {"a.json": [entry("2023-01-01T10:00:00", uri="spotify:track:naive"),
                              entry("2023-01-02T10:00:00Z", uri="spotify:track:aware")]}
        response = _upload(alice, "/onboarding/validate-archive-zip", history)
        assert response.status_code == 200
        assert response.json()["archive_timespan"]["end"].startswith("2023-01-02T10:00:00")


def _legacy_db_with_bad_rows(isolated_env, signed_in, import_zip):
    """An account whose database (from an earlier version) contains unusable timestamps."""
    alice = signed_in("alice")
    import_zip(alice, sample_history())
    bad_rows = [
        ("garbage", "spotify:track:g1", "Bad Song", "Artist A", "Album A", 60_000, "android", 0, "bad-1"),
        (None, "spotify:track:g2", "Null Song", "Artist A", "Album A", 60_000, "android", 0, "bad-2"),
        ("2023-13-45T99:00:00Z", "spotify:track:g3", "Impossible Song", "Artist B", "Album B", 60_000, "ios", 1, "bad-3"),
    ]
    db_path = isolated_env.data_dir / "alice" / "spoolify.db"
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO plays (ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", bad_rows,
        )
    conn.close()
    return alice, db_path


def _all_rows(db_path, table="plays"):
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"SELECT id, ts, track_uri, track_name, artist_name, album_name, ms_played, platform, skipped, hash"
                            f" FROM {table} ORDER BY id").fetchall()
    conn.close()
    return rows


class TestExistingInvalidRows:
    def test_analytics_keep_working_and_report_the_rows(self, isolated_env, signed_in, import_zip):
        alice, _ = _legacy_db_with_bad_rows(isolated_env, signed_in, import_zip)
        for path in ("/dashboard-summary", "/dashboard-summary-filtered?start=2023-01&end=2023-12", "/trends",
                     "/api/wrapped", "/api/wrapped?year=2023", "/stats", "/hourly", "/monthly", "/yearly"):
            assert alice.get(path).status_code == 200, path
        summary = alice.get("/dashboard-summary").json()["data"]
        assert summary["data_quality"] == {"invalid_timestamp_rows": 3}
        # Time-based views exclude the rows; all-time totals still count them.
        assert [m["month"] for m in alice.get("/monthly").json()["data"]] == ["2023-03", "2023-07", "2024-02"]
        assert summary["totals"]["total_plays"] == SAMPLE_IMPORTABLE_ROWS + 3

    def _repair(self, monkeypatch, *args):
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", "repair-timestamps", "alice", *args])
        entrypoint.main()

    def test_dry_run_reports_and_changes_nothing(self, isolated_env, signed_in, import_zip, monkeypatch, capsys):
        _, db_path = _legacy_db_with_bad_rows(isolated_env, signed_in, import_zip)
        before = db_path.read_bytes()
        self._repair(monkeypatch)
        out = capsys.readouterr().out
        assert "3 play(s) have timestamps that cannot be used" in out
        assert "'garbage'" in out and "None" in out and "Impossible Song" in out
        assert "Dry run: nothing was changed" in out
        assert db_path.read_bytes() == before

    def test_apply_quarantines_and_restore_puts_rows_back_exactly(self, isolated_env, signed_in, import_zip, monkeypatch, capsys):
        alice, db_path = _legacy_db_with_bad_rows(isolated_env, signed_in, import_zip)
        original = _all_rows(db_path)

        self._repair(monkeypatch, "--apply")
        assert "Moved 3 row(s) to plays_quarantine" in capsys.readouterr().out
        assert len(_all_rows(db_path)) == SAMPLE_IMPORTABLE_ROWS
        assert sorted(r[0] for r in _all_rows(db_path, "plays_quarantine")) == sorted(r[0] for r in original if r[9].startswith("bad-"))
        assert alice.get("/dashboard-summary").json()["data"]["data_quality"]["invalid_timestamp_rows"] == 0

        self._repair(monkeypatch, "--restore")
        assert "Restored 3 quarantined row(s)" in capsys.readouterr().out
        assert _all_rows(db_path) == original
        assert _all_rows(db_path, "plays_quarantine") == []

    def test_reimport_after_quarantine_does_not_duplicate(self, isolated_env, signed_in, import_zip, monkeypatch, capsys):
        alice, db_path = _legacy_db_with_bad_rows(isolated_env, signed_in, import_zip)
        self._repair(monkeypatch, "--apply")
        totals = import_zip(alice, sample_history()).json()["totals"]
        assert totals["inserted"] == 0
        assert totals["duplicates"] == SAMPLE_IMPORTABLE_ROWS

    def test_repair_refuses_unknown_accounts_without_creating_them(self, monkeypatch, capsys, isolated_env):
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", "repair-timestamps", "nobody"])
        with pytest.raises(SystemExit) as exit_info:
            entrypoint.main()
        assert exit_info.value.code == 1
        assert "no database found" in capsys.readouterr().out
        assert not (isolated_env.data_dir / "nobody").exists()


class TestCliImport:
    def test_cli_refuses_archive_with_unusable_file(self, isolated_env, monkeypatch, capsys):
        import main
        export = isolated_env.import_base / "export"
        export.mkdir()
        (export / "Streaming_History_Audio_2023.json").write_text(json.dumps([entry("2023-01-01T00:00:00Z")]), encoding="utf-8")
        (export / "Broken.json").write_text("{", encoding="utf-8")
        (export / "._Streaming_History_Audio_2023.json").write_bytes(APPLEDOUBLE)
        monkeypatch.setattr(sys, "argv", ["main.py", "--user", "alice", "import", str(export)])
        with pytest.raises(SystemExit):
            main.main()
        out = capsys.readouterr().out
        assert "Nothing was imported" in out and "Broken.json" in out and "._Streaming" not in out
        assert not (isolated_env.data_dir / "alice").exists()
