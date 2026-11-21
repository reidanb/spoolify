"""
Consistent backup and verified restore of the Spoolify data directory.

A backup set contains auth.db, the session signing key (.secret_key) and every user's
spoolify.db, plus manifest.json recording each file's SHA-256, size and row counts.

Consistency: before copying, a write lock (BEGIN IMMEDIATE) is taken on auth.db and on
every user database, and all of them are held together while each is copied with
SQLite's online backup API. No writer in any process can commit while the locks are
held, so the set is one point-in-time snapshot across databases. Readers are not
blocked; writers wait (application connections use a generous busy timeout).

Restore verifies the whole set first, refuses to overwrite a non-empty data directory
unless forced (and then moves it aside rather than deleting it), stages the files,
re-verifies them, and only then swaps them into place. Stop the server before restoring.
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BACKUP_FORMAT = 1
MANIFEST_NAME = "manifest.json"
AUTH_DB = "auth.db"
SECRET_KEY = ".secret_key"
USER_DB = "spoolify.db"


class BackupError(Exception):
    pass


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _restrict(path: Path, mode: int) -> None:
    if os.name == "posix":
        os.chmod(path, mode)


def _user_databases(data_dir: Path):
    return sorted(
        p.relative_to(data_dir).as_posix()
        for p in data_dir.glob(f"*/{USER_DB}")
        if p.is_file()
    )


@contextmanager
def _write_locked(data_dir: Path, timeout: float):
    """Hold a write lock on auth.db and every user database at the same time."""
    connections = {}
    try:
        names = [AUTH_DB] if (data_dir / AUTH_DB).is_file() else []
        # Lock auth.db first: no account can be created while user databases are listed.
        for name in names:
            conn = sqlite3.connect(data_dir / name, timeout=timeout, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            connections[name] = conn
        for name in _user_databases(data_dir):
            conn = sqlite3.connect(data_dir / name, timeout=timeout, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            connections[name] = conn
        yield connections
    finally:
        for conn in connections.values():
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()


def _database_facts(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA trusted_schema = OFF")
        definitions = conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'").fetchall()
        # Spoolify only writes ordinary tables. Reject other schemas before the
        # integrity check can call a virtual-table module.
        if any(sql is not None and not re.match(r"^CREATE\s+TABLE\s", sql, re.IGNORECASE) for _, sql in definitions):
            raise BackupError(f"{path.name} contains an unsupported table definition")
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {name for name, _ in definitions}
        rows = {
            table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in sorted(tables & {"users", "plays", "plays_quarantine"})
        }
    finally:
        conn.close()
    return {"integrity_check": check, "rows": rows}


def create_backup(data_dir, backup_root, lock_timeout: float = 60.0) -> Path:
    """Write a verified, consistent backup set under backup_root and return its path."""
    data_dir = Path(data_dir).resolve()
    backup_root = Path(backup_root).resolve()
    if not (data_dir / AUTH_DB).is_file():
        raise BackupError(f"{data_dir} does not contain {AUTH_DB}; nothing to back up")
    if backup_root == data_dir or data_dir in backup_root.parents:
        raise BackupError("the backup directory must be outside the data directory")

    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = _stamp()
    staging = backup_root / f".incomplete-spoolify-backup-{stamp}"
    final = backup_root / f"spoolify-backup-{stamp}"
    staging.mkdir()
    _restrict(staging, 0o700)
    try:
        with _write_locked(data_dir, lock_timeout) as locks:
            for name in locks:
                target_path = staging / name
                target_path.parent.mkdir(parents=True, exist_ok=True)
                # Copy through a separate connection: SQLite refuses an online backup from
                # a connection that itself holds a write transaction. Reading alongside the
                # held lock is allowed, and nobody else can commit until it is released.
                source = sqlite3.connect(data_dir / name, timeout=lock_timeout)
                target = sqlite3.connect(target_path)
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
            if (data_dir / SECRET_KEY).is_file():
                shutil.copyfile(data_dir / SECRET_KEY, staging / SECRET_KEY)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        files = {}
        for path in sorted(p for p in staging.rglob("*") if p.is_file()):
            name = path.relative_to(staging).as_posix()
            entry = {"sha256": _sha256(path), "bytes": path.stat().st_size}
            if name.endswith(".db"):
                facts = _database_facts(path)
                if facts["integrity_check"] != "ok":
                    raise BackupError(f"copied {name} failed integrity_check: {facts['integrity_check']}")
                entry["rows"] = facts["rows"]
            files[name] = entry
            _restrict(path, 0o600)
        manifest = {
            "format": BACKUP_FORMAT,
            "created_at": created_at,
            "source": str(data_dir),
            "consistency": "all databases write-locked together while copied (SQLite online backup)",
            "files": files,
        }
        (staging / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        _restrict(staging / MANIFEST_NAME, 0o600)
        os.replace(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return final


def verify_backup(backup_dir) -> dict:
    """Check a backup set completely; return its manifest or raise BackupError."""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BackupError(f"{backup_dir} has no {MANIFEST_NAME}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise BackupError(f"{MANIFEST_NAME} is not valid JSON")
    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT or not isinstance(manifest.get("files"), dict):
        raise BackupError(f"unsupported or malformed manifest (expected format {BACKUP_FORMAT})")
    files = manifest["files"]
    if AUTH_DB not in files:
        raise BackupError(f"backup does not contain {AUTH_DB}")

    present = sorted(p.relative_to(backup_dir).as_posix() for p in backup_dir.rglob("*") if p.is_file())
    unexpected = sorted(set(present) - set(files) - {MANIFEST_NAME})
    if unexpected:
        raise BackupError(f"files not listed in the manifest: {', '.join(unexpected)}")
    for name, entry in files.items():
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise BackupError(f"unsafe path in manifest: {name}")
        path = backup_dir / name
        if not path.is_file():
            raise BackupError(f"missing file: {name}")
        if path.stat().st_size != entry.get("bytes") or _sha256(path) != entry.get("sha256"):
            raise BackupError(f"checksum mismatch: {name}")
        if name.endswith(".db"):
            facts = _database_facts(path)
            if facts["integrity_check"] != "ok":
                raise BackupError(f"{name} failed integrity_check: {facts['integrity_check']}")
            if facts["rows"] != entry.get("rows"):
                raise BackupError(f"row counts in {name} do not match the manifest")
    return manifest


def restore_backup(backup_dir, data_dir, force: bool = False):
    """
    Restore a verified backup set into data_dir. If data_dir already has content, refuse
    unless force=True, in which case it is moved aside (never deleted) and that path is
    returned. Returns None when nothing had to be moved.
    """
    backup_dir = Path(backup_dir).resolve()
    data_dir = Path(data_dir).resolve()
    manifest = verify_backup(backup_dir)

    occupied = data_dir.exists() and any(data_dir.iterdir())
    if occupied and not force:
        raise BackupError(
            f"{data_dir} is not empty. Stop the server and re-run with --force to move the "
            "existing data aside (it is kept, not deleted) before restoring."
        )

    stamp = _stamp()
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = data_dir.parent / f".restoring-{data_dir.name}-{stamp}"
    staging.mkdir()
    _restrict(staging, 0o700)
    try:
        for name, entry in manifest["files"].items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(backup_dir / name, target)
            if _sha256(target) != entry["sha256"]:
                raise BackupError(f"copy of {name} does not match the manifest")
            _restrict(target, 0o600)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    moved_aside = None
    if data_dir.exists():
        if occupied:
            moved_aside = data_dir.parent / f"{data_dir.name}.pre-restore-{stamp}"
            os.replace(data_dir, moved_aside)
        else:
            data_dir.rmdir()
    os.replace(staging, data_dir)
    return moved_aside
