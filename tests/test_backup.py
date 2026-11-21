"""
Backup and restore tests (P0-4).

Covers the guarantees backup.py makes:
- a backup set is one point in time across auth.db and every user database, even with
  writers running, and writers wait for the backup instead of failing;
- restore reproduces the data exactly, including sessions (the signing key);
- damaged, tampered or incomplete sets are refused before anything is touched, and
  existing data is moved aside, never deleted.
"""

import json
import os
import shutil
import sqlite3
import sys
import threading

import pytest
from fastapi.testclient import TestClient

import auth
import backup
import db
import entrypoint
from factories import DEFAULT_PASSWORD, entry, sample_history
from importer import import_file_stats
from test_persistence import _restart_application


def _dump(data_dir):
    """Every row of every table in every database under data_dir, plus the signing key."""
    snapshot = {}
    for path in sorted(data_dir.rglob("*.db")):
        conn = sqlite3.connect(path)
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        snapshot[path.relative_to(data_dir).as_posix()] = {
            table: conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in sorted(tables)
        }
        conn.close()
    key = data_dir / ".secret_key"
    snapshot[".secret_key"] = key.read_text() if key.exists() else None
    return snapshot


@pytest.fixture
def populated(signed_in, import_zip, isolated_env):
    """Two accounts with data, a session cookie and the signing key on disk."""
    alice = signed_in("alice")
    assert import_zip(alice, sample_history()).status_code == 200
    signed_in("bob")
    return alice.cookies[auth.SESSION_COOKIE]


@pytest.fixture
def backup_root(tmp_path):
    return tmp_path / "backups"


class TestCreate:
    def test_backup_set_contents_and_manifest(self, populated, isolated_env, backup_root):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        assert path.name.startswith("spoolify-backup-")
        assert [p.name for p in backup_root.iterdir()] == [path.name]  # no staging leftovers
        manifest = json.loads((path / "manifest.json").read_text())
        assert manifest["format"] == backup.BACKUP_FORMAT
        assert sorted(manifest["files"]) == [".secret_key", "alice/spoolify.db", "auth.db"]
        assert manifest["files"]["auth.db"]["rows"] == {"users": 2}
        assert manifest["files"]["alice/spoolify.db"]["rows"] == {"plays": 6}
        assert backup.verify_backup(path) == manifest

    def test_setup_token_and_unrelated_files_are_not_backed_up(self, isolated_env, backup_root):
        auth.ensure_setup_token()
        auth.user_count()
        (isolated_env.data_dir / "notes.txt").write_text("not data")
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        assert sorted(json.loads((path / "manifest.json").read_text())["files"]) == ["auth.db"]

    def test_quarantined_rows_are_included(self, populated, isolated_env, backup_root):
        import integrity
        conn = sqlite3.connect(isolated_env.data_dir / "alice" / "spoolify.db")
        conn.execute("INSERT INTO plays (ts, track_uri, hash) VALUES ('garbage', 'spotify:track:g', 'g')")
        conn.commit()
        integrity.quarantine_invalid_timestamps(conn)
        conn.close()
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        rows = json.loads((path / "manifest.json").read_text())["files"]["alice/spoolify.db"]["rows"]
        assert rows == {"plays": 6, "plays_quarantine": 1}

    def test_refuses_without_auth_db(self, isolated_env, backup_root):
        isolated_env.data_dir.mkdir()
        with pytest.raises(backup.BackupError, match="nothing to back up"):
            backup.create_backup(isolated_env.data_dir, backup_root)

    def test_refuses_backup_directory_inside_data_directory(self, populated, isolated_env):
        with pytest.raises(backup.BackupError, match="outside the data directory"):
            backup.create_backup(isolated_env.data_dir, isolated_env.data_dir / "backups")

    def test_failed_backup_leaves_nothing_behind(self, populated, isolated_env, backup_root, monkeypatch):
        monkeypatch.setattr(backup, "_database_facts", lambda path: {"integrity_check": "corrupt", "rows": {}})
        with pytest.raises(backup.BackupError, match="integrity_check"):
            backup.create_backup(isolated_env.data_dir, backup_root)
        assert list(backup_root.iterdir()) == []

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_backup_files_are_owner_only(self, populated, isolated_env, backup_root):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        assert (path.stat().st_mode & 0o777) == 0o700
        for file in path.rglob("*"):
            if file.is_file():
                assert (file.stat().st_mode & 0o777) == 0o600


class TestWriteCoordination:
    def test_writers_wait_while_backup_holds_the_locks(self, populated, isolated_env):
        done = threading.Event()

        def write():
            conn = db.get_connection("alice")
            with conn:
                conn.execute("INSERT INTO plays (ts, track_uri, hash) VALUES ('2025-01-01T00:00:00Z', 'u', 'during-backup')")
            conn.close()
            auth.create_user("carol", DEFAULT_PASSWORD)
            done.set()

        with backup._write_locked(isolated_env.data_dir, timeout=5):
            writer = threading.Thread(target=write)
            writer.start()
            assert not done.wait(0.5), "a writer committed while the backup held the locks"
        writer.join(10)
        assert done.is_set(), "writer did not resume after the locks were released"
        assert auth.user_exists("carol")

    def test_backup_waits_for_a_write_in_progress(self, populated, isolated_env, backup_root):
        writer = sqlite3.connect(isolated_env.data_dir / "alice" / "spoolify.db", isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO plays (ts, track_uri, hash) VALUES ('2025-01-01T00:00:00Z', 'u', 'in-flight')")
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("path", backup.create_backup(isolated_env.data_dir, backup_root)))
        thread.start()
        thread.join(0.5)
        assert thread.is_alive(), "backup did not wait for the open write transaction"
        writer.execute("COMMIT")
        writer.close()
        thread.join(30)
        rows = json.loads((result["path"] / "manifest.json").read_text())["files"]["alice/spoolify.db"]["rows"]
        assert rows["plays"] == 7  # the committed write is in the snapshot, whole

    def test_backups_under_concurrent_writes_are_point_in_time(self, isolated_env, backup_root, tmp_path, monkeypatch):
        """
        A writer repeatedly (1) imports a file of ROWS plays for alice, then (2) creates
        account wNNN. In any consistent snapshot the number of w-accounts U and imported
        files B satisfy U in {B-1, B}, and no file is half-imported (plays % ROWS == 0).
        Copying the databases one after another without holding all locks could capture
        auth.db later than alice's database and see U > B.
        """
        monkeypatch.setattr(auth, "_hash_password", lambda password: "$2b$04$" + "x" * 53)
        auth.create_user("alice", DEFAULT_PASSWORD)
        conn = db.get_connection("alice")
        db.init_db(conn)
        conn.close()

        ROWS, BATCHES = 25, 40
        stop = threading.Event()
        errors = []

        def writer():
            try:
                for k in range(BATCHES):
                    path = tmp_path / f"batch{k}.json"
                    path.write_text(json.dumps([
                        entry(f"2024-01-01T00:{k % 60:02d}:{i % 60:02d}Z", uri=f"spotify:track:{k}-{i}") for i in range(ROWS)
                    ]), encoding="utf-8")
                    write_conn = db.get_connection("alice")
                    import_file_stats(write_conn, str(path))
                    write_conn.close()
                    assert auth.create_user(f"w{k:03d}", DEFAULT_PASSWORD)
            except Exception as exc:  # surfaced below
                errors.append(exc)
            finally:
                stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        backups = []
        while not stop.is_set() or not backups:
            backups.append(backup.create_backup(isolated_env.data_dir, backup_root))
        thread.join(60)
        assert not errors, errors
        assert len(backups) >= 2

        observed = []
        for path in backups:
            files = backup.verify_backup(path)["files"]
            plays = files["alice/spoolify.db"]["rows"]["plays"]
            accounts = files["auth.db"]["rows"]["users"] - 1  # minus alice
            assert plays % ROWS == 0, f"{path.name}: torn import ({plays} plays)"
            assert accounts in (plays // ROWS - 1, plays // ROWS), f"{path.name}: {accounts} accounts vs {plays // ROWS} files"
            observed.append(plays // ROWS)
        # The test only means something if snapshots were taken while writes were happening.
        assert any(0 < b < BATCHES for b in observed), f"no snapshot caught the writer mid-run: {observed}"


class TestRestore:
    def test_disaster_recovery_round_trip(self, populated, isolated_env, backup_root):
        before = _dump(isolated_env.data_dir)
        path = backup.create_backup(isolated_env.data_dir, backup_root)

        shutil.rmtree(isolated_env.data_dir)  # total loss of the data directory
        assert backup.restore_backup(path, isolated_env.data_dir) is None
        assert _dump(isolated_env.data_dir) == before

        app = _restart_application()
        with TestClient(app) as restarted:
            restarted.cookies.set(auth.SESSION_COOKIE, populated)  # session issued before the backup
            assert restarted.get("/auth/me").json() == {"username": "alice"}
            assert restarted.get("/stats").json()["data"]["overall"]["total_plays"] == 6
            assert restarted.post("/auth/login", json={"username": "bob", "password": DEFAULT_PASSWORD}).status_code == 200

    def test_restore_into_empty_existing_directory(self, populated, isolated_env, backup_root, tmp_path):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        target = tmp_path / "fresh"
        target.mkdir()
        assert backup.restore_backup(path, target) is None
        assert _dump(target) == _dump(isolated_env.data_dir)

    def test_refuses_to_overwrite_existing_data(self, populated, isolated_env, backup_root):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        before = _dump(isolated_env.data_dir)
        with pytest.raises(backup.BackupError, match="not empty"):
            backup.restore_backup(path, isolated_env.data_dir)
        assert _dump(isolated_env.data_dir) == before

    def test_force_moves_existing_data_aside_and_keeps_it(self, populated, isolated_env, backup_root):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        backed_up = _dump(isolated_env.data_dir)
        auth.create_user("carol", DEFAULT_PASSWORD)  # change made after the backup
        newer = _dump(isolated_env.data_dir)

        moved = backup.restore_backup(path, isolated_env.data_dir, force=True)
        assert moved is not None and moved.name.startswith("data.pre-restore-")
        assert _dump(isolated_env.data_dir) == backed_up
        assert _dump(moved) == newer
        assert not any(p.name.startswith(".restoring-") for p in isolated_env.data_dir.parent.iterdir())


class TestVerification:
    @pytest.fixture
    def backup_path(self, populated, isolated_env, backup_root):
        return backup.create_backup(isolated_env.data_dir, backup_root)

    def _assert_refused(self, backup_path, tmp_path, match):
        with pytest.raises(backup.BackupError, match=match):
            backup.verify_backup(backup_path)
        target = tmp_path / "restore-target"
        with pytest.raises(backup.BackupError, match=match):
            backup.restore_backup(backup_path, target)
        assert not target.exists() or not any(target.iterdir())

    def test_virtual_table_is_rejected_before_integrity_check(self, tmp_path, monkeypatch):
        db_file = tmp_path / "backup.db"
        connect = sqlite3.connect
        with connect(db_file) as conn:
            if not conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
                pytest.skip("SQLite has no FTS5 module")
            conn.execute("CREATE VIRTUAL TABLE documents USING fts5(title)")
        conn.close()
        statements = []

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(backup.sqlite3, "connect", traced_connect)
        with pytest.raises(backup.BackupError, match="unsupported table definition"):
            backup._database_facts(db_file)
        assert not any("integrity_check" in statement for statement in statements)

    def test_modified_database_is_detected(self, backup_path, tmp_path):
        db_file = backup_path / "alice" / "spoolify.db"
        data = bytearray(db_file.read_bytes())
        data[-100] ^= 0xFF
        db_file.write_bytes(bytes(data))
        self._assert_refused(backup_path, tmp_path, "checksum mismatch: alice/spoolify.db")

    def test_modified_signing_key_is_detected(self, backup_path, tmp_path):
        (backup_path / ".secret_key").write_text("0" * 64)
        self._assert_refused(backup_path, tmp_path, "checksum mismatch: .secret_key")

    def test_missing_file_is_detected(self, backup_path, tmp_path):
        (backup_path / "auth.db").unlink()
        self._assert_refused(backup_path, tmp_path, "missing file: auth.db")

    def test_unlisted_file_is_detected(self, backup_path, tmp_path):
        (backup_path / "mallory").mkdir()
        (backup_path / "mallory" / "spoolify.db").write_bytes(b"x")
        self._assert_refused(backup_path, tmp_path, "not listed in the manifest")

    def test_corrupt_manifest_is_detected(self, backup_path, tmp_path):
        (backup_path / "manifest.json").write_text("{not json")
        self._assert_refused(backup_path, tmp_path, "not valid JSON")

    def test_unsafe_manifest_path_is_detected(self, backup_path, tmp_path):
        manifest = json.loads((backup_path / "manifest.json").read_text())
        manifest["files"]["../outside.db"] = {"sha256": "0" * 64, "bytes": 0}
        (backup_path / "manifest.json").write_text(json.dumps(manifest))
        self._assert_refused(backup_path, tmp_path, "unsafe path")

    def test_incomplete_backup_directory_is_not_a_backup(self, tmp_path):
        incomplete = tmp_path / ".incomplete-spoolify-backup-x"
        incomplete.mkdir()
        self._assert_refused(incomplete, tmp_path, "no manifest.json")


class TestCli:
    def _run(self, monkeypatch, *argv):
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", *argv])
        try:
            entrypoint.main()
        except SystemExit as exc:
            return exc.code
        return 0

    def test_backup_verify_restore(self, populated, isolated_env, backup_root, monkeypatch, capsys):
        monkeypatch.setenv("SPOOLIFY_BACKUP_DIR", str(backup_root))
        assert self._run(monkeypatch, "backup") == 0
        out = capsys.readouterr().out
        assert "Backup written and verified" in out and "plays=6" in out
        (path,) = backup_root.iterdir()

        assert self._run(monkeypatch, "verify-backup", str(path)) == 0
        assert "Backup is valid: 3 files" in capsys.readouterr().out

        assert self._run(monkeypatch, "restore", str(path)) == 1
        assert "Restore refused" in capsys.readouterr().out
        assert self._run(monkeypatch, "restore", str(path), "--force") == 0
        assert "Previous data was moved to" in capsys.readouterr().out

    def test_verify_reports_damage(self, populated, isolated_env, backup_root, monkeypatch, capsys):
        path = backup.create_backup(isolated_env.data_dir, backup_root)
        (path / ".secret_key").write_text("tampered")
        assert self._run(monkeypatch, "verify-backup", str(path)) == 1
        assert "Backup is NOT valid: checksum mismatch: .secret_key" in capsys.readouterr().out

    def test_backup_output_option(self, populated, monkeypatch, capsys, tmp_path):
        assert self._run(monkeypatch, "backup", "--output", str(tmp_path / "elsewhere")) == 0
        assert len(list((tmp_path / "elsewhere").iterdir())) == 1
