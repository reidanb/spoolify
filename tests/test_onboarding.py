"""
Onboarding regression tests: ZIP validation, ZIP import, archive safety controls,
staging cleanup, idempotent and restart-safe ingestion, and path-based import.
"""

import json
import zipfile

import pytest

import api
from factories import (
    SAMPLE_IMPORTABLE_ROWS, SAMPLE_PODCAST_ROWS, build_zip, build_zip_raw, mark_first_entry_encrypted,
    entry, sample_history, symlink_entry, understate_uncompressed_size, zip_upload,
)


def _staged_leftovers(isolated_env):
    return [p.name for p in isolated_env.temp_dir.iterdir() if p.name.startswith("spoolify_zip")]


def _total_plays(test_client):
    return test_client.get("/stats").json()["data"]["overall"]["total_plays"]


class TestValidateZip:
    def test_reports_archive_shape_and_recommendation(self, signed_in, isolated_env):
        alice = signed_in("alice")
        response = alice.post("/onboarding/validate-archive-zip", files=zip_upload(build_zip(sample_history())))
        assert response.status_code == 200
        body = response.json()
        assert body["archive_type"] == "zip_upload"
        assert body["path"] == "my_spotify_data.zip"
        assert body["json_files_found"] == 2
        assert body["detected_export_type"] == "extended_streaming_history_archive"
        assert body["sampled_entries"] == SAMPLE_IMPORTABLE_ROWS + SAMPLE_PODCAST_ROWS
        assert body["entries_with_track_uri"] == SAMPLE_IMPORTABLE_ROWS
        assert body["entries_missing_track_uri"] == SAMPLE_PODCAST_ROWS
        assert body["expected_key_match_pct"] == 100.0
        assert body["archive_timespan"]["start"].startswith("2023-03-01T08:00:00")
        assert body["archive_timespan"]["end"].startswith("2024-02-11T21:00:00")
        assert body["db_state"] == {"total_rows": 0, "latest_ts": None}
        assert body["recommended_mode"] == "historical_backfill"
        assert body["issues"] == []
        assert _staged_leftovers(isolated_env) == []

    def test_validation_does_not_import(self, signed_in):
        alice = signed_in("alice")
        alice.post("/onboarding/validate-archive-zip", files=zip_upload(build_zip(sample_history())))
        assert _total_plays(alice) == 0

    def test_reflects_existing_database_state(self, signed_in, import_zip):
        alice = signed_in("alice")
        import_zip(alice, sample_history())
        body = alice.post("/onboarding/validate-archive-zip", files=zip_upload(build_zip(sample_history()))).json()
        assert body["db_state"]["total_rows"] == SAMPLE_IMPORTABLE_ROWS
        assert body["db_state"]["latest_ts"].startswith("2024-02-11T21:00:00")

    def test_flags_account_info_export(self, signed_in):
        alice = signed_in("alice")
        files = {**sample_history(), "Spotify Account Data/Userdata.json": {"username": "x"}}
        body = alice.post("/onboarding/validate-archive-zip", files=zip_upload(build_zip(files))).json()
        assert body["detected_export_type"] == "account_info_export"
        assert body["account_export_markers_found"] == ["userdata.json"]
        assert body["issues"]


class TestImportZip:
    def test_imports_history_and_reports_counts(self, signed_in, import_zip, isolated_env):
        alice = signed_in("alice")
        response = import_zip(alice, sample_history())
        assert response.status_code == 200
        body = response.json()
        assert body["user"] == "alice"
        assert body["mode"] == "historical_backfill"
        assert body["files_processed"] == 2
        assert body["totals"] == {
            "inserted": SAMPLE_IMPORTABLE_ROWS,
            "duplicates": 0,
            "attempted": SAMPLE_IMPORTABLE_ROWS,
            "skipped_missing_track_uri": SAMPLE_PODCAST_ROWS,
            "rejected_invalid": 0,
            "total_rows": SAMPLE_IMPORTABLE_ROWS,
        }
        assert sorted(f["file"] for f in body["files"]) == [
            "Streaming_History_Audio_2023.json", "Streaming_History_Audio_2024.json",
        ]
        assert _total_plays(alice) == SAMPLE_IMPORTABLE_ROWS
        assert _staged_leftovers(isolated_env) == []

    def test_reimporting_the_same_archive_adds_nothing(self, signed_in, import_zip):
        alice = signed_in("alice")
        import_zip(alice, sample_history())
        totals = import_zip(alice, sample_history()).json()["totals"]
        assert totals["inserted"] == 0
        assert totals["duplicates"] == SAMPLE_IMPORTABLE_ROWS
        assert totals["total_rows"] == SAMPLE_IMPORTABLE_ROWS
        assert _total_plays(alice) == SAMPLE_IMPORTABLE_ROWS

    def test_newer_overlapping_export_adds_only_new_plays(self, signed_in, import_zip):
        alice = signed_in("alice")
        import_zip(alice, sample_history())
        newer = sample_history()
        newer["Spotify Extended Streaming History/Streaming_History_Audio_2024.json"].append(
            entry("2024-03-01T07:00:00Z", uri="spotify:track:c1", track="New Song", artist="Artist C")
        )
        totals = import_zip(alice, newer, mode="ongoing_sync_prep").json()["totals"]
        assert totals["inserted"] == 1
        assert totals["duplicates"] == SAMPLE_IMPORTABLE_ROWS
        assert totals["total_rows"] == SAMPLE_IMPORTABLE_ROWS + 1

    def test_same_file_name_in_different_folders_is_imported_from_both(self, signed_in, import_zip):
        alice = signed_in("alice")
        files = {
            "first/Streaming_History_Audio_2023.json": [entry("2023-01-01T10:00:00Z", uri="spotify:track:x1")],
            "second/Streaming_History_Audio_2023.json": [entry("2023-01-02T10:00:00Z", uri="spotify:track:x2")],
        }
        assert import_zip(alice, files).json()["totals"]["inserted"] == 2

    def test_non_json_members_are_ignored(self, signed_in, import_zip):
        alice = signed_in("alice")
        files = {**sample_history(), "ReadMeFirst_ExtendedStreamingHistory.pdf": b"%PDF-1.4 not really"}
        assert import_zip(alice, files).json()["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS

    def test_account_info_export_is_refused_without_writing(self, signed_in, import_zip):
        alice = signed_in("alice")
        files = {**sample_history(), "Spotify Account Data/Identity.json": {"displayName": "x"}}
        response = import_zip(alice, files)
        assert response.status_code == 400
        assert "identity.json" in response.json()["detail"]
        assert _total_plays(alice) == 0

    def test_unknown_mode_is_rejected(self, signed_in, import_zip):
        alice = signed_in("alice")
        response = import_zip(alice, sample_history(), mode="overwrite_everything")
        assert response.status_code == 400
        assert _total_plays(alice) == 0


class TestRestartSafeIngestion:
    def test_interrupted_import_keeps_completed_files_and_resumes_cleanly(
        self, signed_in, import_zip, monkeypatch, isolated_env,
    ):
        """
        Files are committed one transaction each. If an import dies part-way, rows from
        completed files are kept, the failing file leaves nothing behind, and re-running
        the import adds exactly the missing rows.
        """
        alice = signed_in("alice")
        real_import = api.import_file_stats
        calls = {"n": 0}

        def fail_on_second_file(conn, path, **options):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated crash mid-import")
            return real_import(conn, path, **options)

        monkeypatch.setattr(api, "import_file_stats", fail_on_second_file)
        failed = import_zip(alice, sample_history())
        assert failed.status_code == 500
        assert failed.json() == {"detail": "Import failed"}
        assert _total_plays(alice) == 4  # the 2023 file's importable rows only
        assert alice.get("/dashboard-summary").json()["data"]["archive_status"]["last_import_ms"] is None
        assert _staged_leftovers(isolated_env) == []

        monkeypatch.setattr(api, "import_file_stats", real_import)
        totals = import_zip(alice, sample_history()).json()["totals"]
        assert totals["inserted"] == 2
        assert totals["duplicates"] == 4
        assert totals["total_rows"] == SAMPLE_IMPORTABLE_ROWS


class TestZipSafety:
    """Each case must be refused with 400, import nothing and leave no staged files."""

    @pytest.fixture
    def alice(self, signed_in):
        return signed_in("alice")

    @pytest.fixture(params=["/onboarding/validate-archive-zip", "/onboarding/import-zip"])
    def endpoint(self, request):
        return request.param

    def _assert_refused(self, test_client, endpoint, content, isolated_env, detail_fragment, filename="export.zip"):
        response = test_client.post(endpoint, files=zip_upload(content, filename=filename))
        assert response.status_code == 400, response.text
        assert detail_fragment in response.json()["detail"]
        assert _total_plays(test_client) == 0
        assert _staged_leftovers(isolated_env) == []

    def test_non_zip_filename(self, alice, endpoint, isolated_env):
        self._assert_refused(alice, endpoint, build_zip(sample_history()), isolated_env,
                             "Please upload a .zip archive", filename="export.tar")

    def test_corrupt_zip(self, alice, endpoint, isolated_env):
        self._assert_refused(alice, endpoint, b"PK\x03\x04 definitely not a zip", isolated_env,
                             "not a valid ZIP archive")

    def test_zip_without_json(self, alice, endpoint, isolated_env):
        self._assert_refused(alice, endpoint, build_zip({"notes.txt": "hello"}), isolated_env,
                             "No .json files found")

    @pytest.mark.parametrize("name", [
        "../escape.json",
        "nested/../../escape.json",
        "/absolute/escape.json",
        "..\\windows\\escape.json",
    ])
    def test_path_traversal_entries(self, alice, endpoint, isolated_env, name):
        content = build_zip({name: [entry("2023-01-01T00:00:00Z")]})
        self._assert_refused(alice, endpoint, content, isolated_env, "unsafe file paths")

    def test_symlink_entries(self, alice, endpoint, isolated_env):
        content = build_zip_raw([symlink_entry("history.json", "/etc/passwd")])
        self._assert_refused(alice, endpoint, content, isolated_env, "symlink")

    def test_encrypted_entries(self, alice, endpoint, isolated_env):
        content = mark_first_entry_encrypted(build_zip({"history.json": "[]"}))
        self._assert_refused(alice, endpoint, content, isolated_env, "Encrypted ZIP entries")

    def test_upload_size_limit(self, alice, endpoint, isolated_env, monkeypatch):
        monkeypatch.setattr(api, "MAX_ZIP_UPLOAD_BYTES", 512)
        content = build_zip({"history.json": "x" * 4096}, compression=zipfile.ZIP_STORED)
        self._assert_refused(alice, endpoint, content, isolated_env, "ZIP upload is too large")

    def test_entry_count_limit(self, alice, endpoint, isolated_env, monkeypatch):
        monkeypatch.setattr(api, "MAX_ZIP_ENTRIES", 3)
        content = build_zip({f"file{i}.txt": "x" for i in range(4)})
        self._assert_refused(alice, endpoint, content, isolated_env, "too many entries")

    def test_json_file_count_limit(self, alice, endpoint, isolated_env, monkeypatch):
        monkeypatch.setattr(api, "MAX_ZIP_JSON_FILES", 1)
        self._assert_refused(alice, endpoint, build_zip(sample_history()), isolated_env, "too many JSON files")

    def test_declared_per_file_size_limit(self, alice, endpoint, isolated_env, monkeypatch):
        monkeypatch.setattr(api, "MAX_ZIP_FILE_UNCOMPRESSED_BYTES", 1024)
        content = build_zip({"history.json": json.dumps([entry("2023-01-01T00:00:00Z")] * 20)})
        self._assert_refused(alice, endpoint, content, isolated_env, "too large after decompression")

    def test_total_uncompressed_size_limit(self, alice, endpoint, isolated_env, monkeypatch):
        monkeypatch.setattr(api, "MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES", 1024)
        files = {f"part{i}.json": json.dumps([entry("2023-01-01T00:00:00Z")] * 3) for i in range(3)}
        self._assert_refused(alice, endpoint, build_zip(files), isolated_env, "Total decompressed JSON size")

    def test_suspicious_compression_ratio(self, alice, endpoint, isolated_env):
        content = build_zip({"history.json": "[" + " " * (4 * 1024 * 1024) + "]"})
        self._assert_refused(alice, endpoint, content, isolated_env, "suspicious compression ratio")

    def test_entry_that_understates_its_decompressed_size(self, alice, endpoint, isolated_env):
        """A crafted header claiming a tiny size must not let a large payload through."""
        payload = b"[" + b" " * 200_000 + b"]"
        honest = build_zip({"history.json": payload})
        crafted = understate_uncompressed_size(honest, real_size=len(payload), claimed_size=100)
        self._assert_refused(alice, endpoint, crafted, isolated_env, "not a valid ZIP archive")


class TestPathImport:
    """Server-side path import (not used by the UI). See C-14 for the exposure concern."""

    def _write_export(self, directory):
        directory.mkdir(parents=True)
        for name, entries in sample_history().items():
            (directory / name.rsplit("/", 1)[-1]).write_text(json.dumps(entries), encoding="utf-8")
        return directory

    def test_directory_inside_import_base_is_imported(self, signed_in, isolated_env):
        alice = signed_in("alice")
        export = self._write_export(isolated_env.import_base / "export")
        validated = alice.post("/onboarding/validate-archive", json={"path": str(export)})
        assert validated.status_code == 200
        assert validated.json()["archive_type"] == "directory"
        imported = alice.post("/onboarding/import", json={"path": str(export)})
        assert imported.status_code == 200
        assert imported.json()["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS

    def test_single_json_file_is_accepted(self, signed_in, isolated_env):
        alice = signed_in("alice")
        export = self._write_export(isolated_env.import_base / "export")
        target = export / "Streaming_History_Audio_2024.json"
        response = alice.post("/onboarding/import", json={"path": str(target)})
        assert response.status_code == 200
        assert response.json()["totals"]["inserted"] == 2

    @pytest.mark.parametrize("endpoint", ["/onboarding/validate-archive", "/onboarding/import"])
    def test_paths_outside_import_base_are_refused(self, signed_in, isolated_env, tmp_path, endpoint):
        alice = signed_in("alice")
        outside = self._write_export(tmp_path / "outside")
        for candidate in (str(outside), str(isolated_env.import_base / ".." / "outside")):
            response = alice.post(endpoint, json={"path": candidate})
            assert response.status_code == 400
            assert "allowed import directory" in response.json()["detail"]
        assert _total_plays(alice) == 0

    def test_directory_entries_must_resolve_inside_import_base(self, signed_in, isolated_env, tmp_path):
        outside = tmp_path / "private.json"
        outside.write_text("[]", encoding="utf-8")
        try:
            (isolated_env.import_base / "history.json").symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            pytest.skip("Windows symlink creation requires developer mode or elevated privileges")
        alice = signed_in("alice")
        response = alice.post("/onboarding/validate-archive", json={"path": str(isolated_env.import_base)})
        assert response.status_code == 400
        assert "outside the allowed import directory" in response.json()["detail"]

    def test_non_json_file_is_refused(self, signed_in, isolated_env):
        alice = signed_in("alice")
        target = isolated_env.import_base / "notes.txt"
        target.write_text("hello")
        assert alice.post("/onboarding/import", json={"path": str(target)}).status_code == 400
