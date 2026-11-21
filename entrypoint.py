#!/usr/bin/env python3
"""
Spoolify entry point.
Routes to CLI mode (main.py) or API mode (api.py) based on command.

Usage:
  python entrypoint.py import <path>      # CLI: Import data
  python entrypoint.py stats              # CLI: Show statistics
  python entrypoint.py serve              # API: Start FastAPI server
"""

import sys
import os
import logging
import logging.handlers


LOG_LEVEL = os.environ.get("SPOOLIFY_LOG_LEVEL", "INFO").upper()
LOG_FILE = os.environ.get("SPOOLIFY_LOG_FILE", "")


def _configure_logging() -> None:
    """Configure root logger: always log to stderr; optionally to a rotating file."""
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    datefmt = "%Y-%m-%dT%H:%M:%SZ"

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]

    if LOG_FILE:
        file_handler = logging.handlers.RotatingFileHandler(
            LOG_FILE,
            maxBytes=10 * 1024 * 1024,  # 10 MB per file
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))
        handlers.append(file_handler)

    logging.basicConfig(level=LOG_LEVEL, format=fmt, datefmt=datefmt, handlers=handlers)

def run_cli():
    """Run CLI interface."""
    from main import main
    main()


def _prompt_new_password(username: str) -> str:
    import getpass
    from auth import CredentialError, validate_password

    try:
        new_password = getpass.getpass(f"New password for {username}: ")
        confirm = getpass.getpass("Confirm new password: ")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(1)

    if new_password != confirm:
        print("Error: passwords do not match")
        sys.exit(1)
    try:
        validate_password(new_password)
    except CredentialError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    return new_password


def _run_reset_password():
    from auth import user_exists, reset_password

    if len(sys.argv) < 3:
        print("Usage: python entrypoint.py reset-password <username>")
        sys.exit(1)

    username = sys.argv[2]
    if not user_exists(username):
        print(f"Error: no account found for '{username}'")
        sys.exit(1)

    new_password = _prompt_new_password(username)
    reset_password(username, new_password)
    print(f"Password updated for '{username}'; all of their sessions were signed out.")


def _run_revoke_sessions():
    from auth import revoke_all_sessions, user_exists

    args = sys.argv[2:]
    if len(args) != 1:
        print("Usage: python entrypoint.py revoke-sessions <username> | --all-users")
        sys.exit(1)
    if args[0] == "--all-users":
        print(f"Signed out {revoke_all_sessions()} session(s) across all accounts.")
        return
    if not user_exists(args[0]):
        print(f"Error: no account found for '{args[0]}'")
        sys.exit(1)
    print(f"Signed out {revoke_all_sessions(args[0])} session(s) for '{args[0]}'.")


def _run_create_user():
    from auth import CredentialError, create_user, validate_new_username

    if len(sys.argv) < 3:
        print("Usage: python entrypoint.py create-user <username>")
        sys.exit(1)

    username = sys.argv[2]
    try:
        validate_new_username(username)
    except CredentialError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    password = _prompt_new_password(username)
    if not create_user(username, password):
        print(f"Error: an account named '{username}' already exists")
        sys.exit(1)
    print(f"Account created for '{username}'")


def _run_repair_timestamps():
    """Report, quarantine or restore stored plays whose timestamps cannot be used."""
    import sqlite3
    import db
    import integrity

    usage = "Usage: python entrypoint.py repair-timestamps <username> [--apply | --restore]"
    args = sys.argv[2:]
    if not args or args[0].startswith("--") or len(args) > 2 or (len(args) == 2 and args[1] not in ("--apply", "--restore")):
        print(usage)
        sys.exit(1)
    username, mode = args[0], (args[1] if len(args) == 2 else None)
    try:
        db_path = os.path.join(db.DATA_DIR, db._safe_username(username), "spoolify.db")
    except ValueError:
        print(f"Error: invalid username '{username}'")
        sys.exit(1)
    if not os.path.isfile(db_path):
        print(f"Error: no database found for '{username}'")
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    try:
        if mode == "--restore":
            result = integrity.restore_quarantined(conn)
            print(f"Restored {result['restored']} quarantined row(s) to plays.")
            if result["conflicts"]:
                print(f"{result['conflicts']} row(s) could not be restored and remain quarantined.")
            return

        rows = integrity.find_invalid_timestamp_rows(conn)
        print(f"{len(rows)} play(s) have timestamps that cannot be used by the analytics.")
        for row in rows[:20]:
            print(f"  id={row['id']} ts={row['ts']!r} track={row['track']!r} artist={row['artist']!r}")
        if len(rows) > 20:
            print(f"  ... and {len(rows) - 20} more")
        if mode is None:
            if rows:
                print("Dry run: nothing was changed. Take a backup, then re-run with --apply to move these rows")
                print("into the plays_quarantine table of the same database (reversible with --restore).")
        elif rows:
            moved = integrity.quarantine_invalid_timestamps(conn)
            print(f"Moved {moved} row(s) to plays_quarantine. Undo with --restore.")
        already = integrity.quarantined_count(conn)
        if already:
            print(f"{already} row(s) are currently quarantined.")
    finally:
        conn.close()


def _data_dir() -> str:
    import db
    return db.DATA_DIR


def _run_backup():
    import backup

    args = sys.argv[2:]
    if args and (args[0] != "--output" or len(args) != 2):
        print("Usage: python entrypoint.py backup [--output <directory>]")
        sys.exit(1)
    output = args[1] if args else os.environ.get("SPOOLIFY_BACKUP_DIR", "backups")
    try:
        path = backup.create_backup(_data_dir(), output)
    except (backup.BackupError, OSError) as exc:
        print(f"Backup failed: {exc}")
        sys.exit(1)
    manifest = backup.verify_backup(path)
    print(f"Backup written and verified: {path}")
    for name, entry in sorted(manifest["files"].items()):
        rows = ", ".join(f"{k}={v}" for k, v in entry.get("rows", {}).items())
        print(f"  {name}  {entry['bytes']} bytes{'  ' + rows if rows else ''}")
    print("The backup contains the session signing key; store it as securely as the data itself.")


def _run_verify_backup():
    import backup

    if len(sys.argv) != 3:
        print("Usage: python entrypoint.py verify-backup <backup-directory>")
        sys.exit(1)
    try:
        manifest = backup.verify_backup(sys.argv[2])
    except backup.BackupError as exc:
        print(f"Backup is NOT valid: {exc}")
        sys.exit(1)
    print(f"Backup is valid: {len(manifest['files'])} files, created {manifest['created_at']}")


def _run_restore():
    import backup

    args = sys.argv[2:]
    if not args or len(args) > 2 or (len(args) == 2 and args[1] != "--force"):
        print("Usage: python entrypoint.py restore <backup-directory> [--force]")
        print("Stop the Spoolify server first. --force moves existing data aside; it is not deleted.")
        sys.exit(1)
    try:
        moved = backup.restore_backup(args[0], _data_dir(), force=len(args) == 2)
    except backup.BackupError as exc:
        print(f"Restore refused: {exc}")
        sys.exit(1)
    print(f"Restored {args[0]} into {os.path.abspath(_data_dir())}")
    if moved:
        print(f"Previous data was moved to {moved}")


def _announce_setup_token() -> None:
    """If no account exists yet, tell the operator where the first-run setup token is."""
    from auth import ensure_setup_token, _setup_token_path

    if ensure_setup_token() is None:
        return
    if os.environ.get("SPOOLIFY_SETUP_TOKEN", "").strip():
        source = "the SPOOLIFY_SETUP_TOKEN environment variable"
    else:
        source = f"the file {os.path.abspath(_setup_token_path())}"
    logging.getLogger("spoolify").warning(
        "No accounts exist yet. Open /setup and enter the setup token from %s, "
        "or create an account with: python entrypoint.py create-user <username>",
        source,
    )


def run_api():
    """Run API server."""
    _configure_logging()
    try:
        import uvicorn
    except ImportError:
        print("Error: FastAPI and uvicorn are required for API mode.")
        print("Install with: pip install fastapi uvicorn")
        sys.exit(1)

    from api import app

    _announce_setup_token()

    # Parse optional host:port from remaining args
    host = os.environ.get("SPOOLIFY_API_HOST", "127.0.0.1")
    port = int(os.environ.get("SPOOLIFY_API_PORT", "8000"))

    print(f"Starting Spoolify API on {host}:{port}")
    if app.docs_url:
        print(f"Documentation: http://localhost:{port}{app.docs_url}")
    if LOG_FILE:
        print(f"Logging to: {LOG_FILE}")
    uvicorn.run(app, host=host, port=port, log_level=LOG_LEVEL.lower())


def main():
    """Main entry point: route to CLI or API."""
    if len(sys.argv) < 2:
        print("Usage:")
        print("  python entrypoint.py serve                        Start FastAPI server")
        print("  python entrypoint.py create-user <username>       Create an account")
        print("  python entrypoint.py reset-password <username>    Reset a user's password (signs out their sessions)")
        print("  python entrypoint.py revoke-sessions <username> | --all-users")
        print("                                                    Sign out every session of an account (or all)")
        print("  python entrypoint.py repair-timestamps <username> [--apply | --restore]")
        print("                                                    Report/quarantine plays with unusable timestamps")
        print("  python entrypoint.py backup [--output <dir>]      Write a consistent, verified backup set")
        print("  python entrypoint.py verify-backup <dir>          Check a backup set")
        print("  python entrypoint.py restore <dir> [--force]      Restore a backup set (server stopped)")
        print("  python entrypoint.py <cli-command> ...            Run CLI command")
        print()
        print("Available CLI commands:")
        print("  import <path>    Import Spotify JSON file or directory")
        print("  stats            Show overall statistics")
        print("  top-artists      Show top 10 artists by listening time")
        print("  top-tracks       Show top 10 tracks by listening time")
        print("  monthly          Show monthly listening stats")
        print("  yearly           Show yearly listening stats")
        print("  hourly           Show hour-of-day listening patterns")
        print("  trends           Show yearly trend analysis (JSON format)")
        print("  insights         Show listening insights and trends")
        print("  wrapped [--year <year>]  Show yearly wrapped summary")
        sys.exit(1)

    command = sys.argv[1]

    if command == "serve":
        run_api()
    elif command == "reset-password":
        _run_reset_password()
    elif command == "create-user":
        _run_create_user()
    elif command == "revoke-sessions":
        _run_revoke_sessions()
    elif command == "repair-timestamps":
        _run_repair_timestamps()
    elif command == "backup":
        _run_backup()
    elif command == "verify-backup":
        _run_verify_backup()
    elif command == "restore":
        _run_restore()
    else:
        run_cli()


if __name__ == "__main__":
    main()
