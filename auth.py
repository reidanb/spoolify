import functools
import hmac
import logging
import os
import re
import secrets
import sqlite3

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
    if os.path.isfile(key_path):
        with open(key_path) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(key_path, "w") as f:
        f.write(key)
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
    validate_password(new_password)
    pw_hash = _hash_password(new_password)
    conn = _auth_conn()
    cur = conn.execute("UPDATE users SET password_hash = ? WHERE username = ?", (pw_hash, username))
    conn.commit()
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

def make_session_token(username: str) -> str:
    s = URLSafeTimedSerializer(_secret_key())
    return s.dumps(username, salt="session")


def verify_session_token(token: str) -> str | None:
    s = URLSafeTimedSerializer(_secret_key())
    try:
        return s.loads(token, salt="session", max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
