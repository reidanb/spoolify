import functools
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time

import bcrypt
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("SPOOLIFY_DATA_DIR", "data")
AUTH_DB_PATH = os.path.join(DATA_DIR, "auth.db")
SESSION_COOKIE = "spoolify_session"
SESSION_MAX_AGE = 30 * 24 * 3600  # 30 days

# Account names become directory names under DATA_DIR, so new accounts are limited to
# a portable, case-insensitive-safe set. Existing accounts are not re-validated.
USERNAME_RULES = (
    "Username must be 3-32 characters of lowercase letters, digits, '.', '_' or '-', "
    "starting with a letter or digit and not ending with '.'"
)
_NEW_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,30}[a-z0-9_-]$")
_WINDOWS_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_BYTES = 72  # bcrypt only uses the first 72 bytes; bcrypt>=5 rejects longer input.


class CredentialError(ValueError):
    """Raised when a username or password does not meet the account policy."""


def validate_new_username(username: str) -> str:
    if not isinstance(username, str) or not _NEW_USERNAME_RE.match(username):
        raise CredentialError(USERNAME_RULES)
    if username.split(".")[0] in _WINDOWS_RESERVED_NAMES:
        raise CredentialError("That username is reserved; please choose another.")
    return username


def validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise CredentialError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise CredentialError(f"Password must be at most {MAX_PASSWORD_BYTES} bytes.")
    return password


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode()


def _check_password(password: str, password_hash: str) -> bool:
    # Hashes created before the 72-byte limit was enforced were computed by bcrypt on the
    # first 72 bytes only, so verifying the same prefix keeps those passwords working.
    return bcrypt.checkpw(password.encode("utf-8")[:MAX_PASSWORD_BYTES], password_hash.encode())


@functools.cache
def _dummy_hash() -> str:
    return _hash_password(secrets.token_urlsafe(16))


def _secret_key() -> str:
    env = os.environ.get("SPOOLIFY_SECRET_KEY", "").strip()
    if env:
        return env
    key_path = os.path.join(DATA_DIR, ".secret_key")
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.isfile(key_path):
        fd, pending = tempfile.mkstemp(prefix=".secret-", dir=DATA_DIR)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(secrets.token_hex(32))
                file.flush()
                os.fsync(file.fileno())
            # Publish the complete key only if another process has not created it.
            try:
                os.link(pending, key_path)
            except FileExistsError:
                pass
        finally:
            os.unlink(pending)
    with open(key_path, encoding="utf-8") as file:
        key = file.read().strip()
    if not key:
        raise RuntimeError("The persisted session signing key is empty. Restore the key or configure SPOOLIFY_SECRET_KEY.")
    return key


def _auth_conn():
    os.makedirs(DATA_DIR, exist_ok=True)
    # Writers wait (rather than fail) while a backup briefly holds the write lock.
    conn = sqlite3.connect(AUTH_DB_PATH, timeout=30)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Server-side session records: the cookie carries a signed session id, and only its
    # SHA-256 is stored, so this table cannot be turned back into valid cookies.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            created_at REAL NOT NULL,
            revoked_at REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_username ON sessions(username)")
    conn.commit()
    return conn


def user_count() -> int:
    conn = _auth_conn()
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    return count


def _insert_user(conn, username: str, pw_hash: str, only_if_first: bool) -> bool:
    """Insert inside one write transaction so the checks and the insert are atomic."""
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        if only_if_first and conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            conn.execute("ROLLBACK")
            return False
        taken = conn.execute("SELECT 1 FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()
        if taken:
            conn.execute("ROLLBACK")
            return False
        conn.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)", (username, pw_hash))
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def create_user(username: str, password: str) -> bool:
    """Create an account. Returns False if the name is taken (case-insensitively)."""
    validate_new_username(username)
    validate_password(password)
    pw_hash = _hash_password(password)
    conn = _auth_conn()
    try:
        created = _insert_user(conn, username, pw_hash, only_if_first=False)
    finally:
        conn.close()
    if created:
        _discard_setup_token()
    return created


def create_first_user(username: str, password: str) -> bool:
    """Create the initial account. Returns False if any account already exists."""
    validate_new_username(username)
    validate_password(password)
    pw_hash = _hash_password(password)
    conn = _auth_conn()
    try:
        created = _insert_user(conn, username, pw_hash, only_if_first=True)
    finally:
        conn.close()
    if created:
        _discard_setup_token()
    return created


def user_exists(username: str) -> bool:
    conn = _auth_conn()
    row = conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()
    return row is not None


def reset_password(username: str, new_password: str) -> bool:
    """Set a new password and sign the account out of every session, atomically."""
    validate_password(new_password)
    pw_hash = _hash_password(new_password)
    conn = _auth_conn()
    try:
        with conn:
            cur = conn.execute("UPDATE users SET password_hash = ? WHERE username = ?", (pw_hash, username))
            if cur.rowcount > 0:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE username = ? AND revoked_at IS NULL",
                    (_now(), username),
                )
    finally:
        conn.close()
    return cur.rowcount > 0


def verify_user(username: str, password: str) -> bool:
    conn = _auth_conn()
    row = conn.execute("SELECT password_hash FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()
    if not row:
        # Spend the same bcrypt work as a real check so timing does not reveal accounts.
        _check_password(password, _dummy_hash())
        return False
    return _check_password(password, row[0])


# ── First-run setup token ──────────────────────────────────────────────────────

def _setup_token_path() -> str:
    return os.path.join(DATA_DIR, ".setup_token")


def _discard_setup_token() -> None:
    try:
        os.remove(_setup_token_path())
    except FileNotFoundError:
        pass


def ensure_setup_token() -> str | None:
    """
    Return the token required to create the first account, or None once an account
    exists. SPOOLIFY_SETUP_TOKEN takes precedence; otherwise a random token is
    generated once and kept in DATA_DIR/.setup_token (owner-only permissions) until
    the first account is created.
    """
    if user_count() > 0:
        _discard_setup_token()
        return None
    env = os.environ.get("SPOOLIFY_SETUP_TOKEN", "").strip()
    if env:
        return env
    path = _setup_token_path()
    os.makedirs(DATA_DIR, exist_ok=True)
    token = secrets.token_urlsafe(24)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(path) as f:
            return f.read().strip()
    with os.fdopen(fd, "w") as f:
        f.write(token)
    logger.warning("First-run setup token generated and stored in %s", path)
    return token


def check_setup_token(candidate: str) -> bool:
    expected = ensure_setup_token()
    if not expected or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(candidate.strip().encode(), expected.encode())


# ── Sessions ───────────────────────────────────────────────────────────────────
#
# A session cookie is a signed {"u": username, "s": session id}. It is accepted only if
# the signature is valid and within SESSION_MAX_AGE, and a matching, unrevoked session
# record exists for an account that still exists. Revocation therefore takes effect on
# the next request:
#   - revoke_session:       one browser/device (logout)
#   - revoke_all_sessions:  every session of an account ("sign out everywhere")
#   - reset_password:       revokes every session of the account
# Cookies issued before server-side sessions existed (a bare signed username) are
# rejected, so users sign in once after upgrading.

SESSION_SALT = "session.v2"


def _now() -> float:
    return time.time()


def _session_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _read_session_cookie(token: str):
    """Return (username, session_id) from a correctly signed, unexpired cookie, else None."""
    if not token or not isinstance(token, str):
        return None
    serializer = URLSafeTimedSerializer(_secret_key())
    try:
        payload = serializer.loads(token, salt=SESSION_SALT, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    username, session_id = payload.get("u"), payload.get("s")
    if not isinstance(username, str) or not isinstance(session_id, str) or not session_id:
        return None
    return username, session_id


def make_session_token(username: str) -> str:
    session_id = secrets.token_urlsafe(32)
    now = _now()
    conn = _auth_conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO sessions (token_hash, username, created_at) VALUES (?, ?, ?)",
                (_session_hash(session_id), username, now),
            )
            # Keep the table bounded: drop records that can no longer authenticate anyone.
            conn.execute("DELETE FROM sessions WHERE created_at < ?", (now - SESSION_MAX_AGE,))
    finally:
        conn.close()
    return URLSafeTimedSerializer(_secret_key()).dumps({"u": username, "s": session_id}, salt=SESSION_SALT)


def verify_session_token(token: str) -> str | None:
    parsed = _read_session_cookie(token)
    if parsed is None:
        return None
    username, session_id = parsed
    conn = _auth_conn()
    try:
        row = conn.execute(
            """
            SELECT s.username FROM sessions s JOIN users u ON u.username = s.username
            WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.created_at >= ?
            """,
            (_session_hash(session_id), _now() - SESSION_MAX_AGE),
        ).fetchone()
    finally:
        conn.close()
    return username if row and row[0] == username else None


def revoke_session(token: str) -> bool:
    """Revoke the single session a cookie belongs to. Returns True if one was revoked."""
    parsed = _read_session_cookie(token)
    if parsed is None:
        return False
    conn = _auth_conn()
    try:
        with conn:
            cur = conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                (_now(), _session_hash(parsed[1])),
            )
    finally:
        conn.close()
    return cur.rowcount > 0


def revoke_all_sessions(username: str | None = None) -> int:
    """Revoke every session of one account, or of all accounts when username is None."""
    conn = _auth_conn()
    try:
        with conn:
            if username is None:
                cur = conn.execute("UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL", (_now(),))
            else:
                cur = conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE username = ? AND revoked_at IS NULL",
                    (_now(), username),
                )
    finally:
        conn.close()
    return cur.rowcount
