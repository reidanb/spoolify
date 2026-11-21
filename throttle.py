"""
Sign-in throttling (C-08).

Failed sign-ins are recorded in auth.db (not process memory), so limits survive
restarts and are shared by every worker. Three independent limits apply:

1. Per client IP (untrusted clients): at most IP_MAX_FAILURES failures per WINDOW_SECONDS.
   Behind a reverse proxy, configure uvicorn's FORWARDED_ALLOW_IPS so the real client
   address is used; otherwise every client shares the proxy's address.
2. Per account name, for clients without a trusted-device cookie for that account:
   after ACCOUNT_FREE_FAILURES failures in the window, each further attempt must wait
   2**(failures - ACCOUNT_FREE_FAILURES) seconds after the latest failure, capped at
   MAX_DELAY_SECONDS. This slows distributed guessing against one account without ever
   locking it, and is applied identically to names that do not exist, so throttling
   does not reveal which accounts exist.
3. Per trusted device: a browser that has signed in to an account before carries a
   signed device cookie, and its failures are counted per device instead of per
   account. An attacker failing against an account therefore cannot lock its owner
   out of their own devices.

Throttled attempts are refused before the password is checked. Keys are stored only
as SHA-256 hashes (attempted usernames may be mistyped passwords), rows older than the
window are pruned, and the table is capped at MAX_ROWS. A semaphore bounds concurrent
bcrypt verifications so a flood of attempts cannot monopolise the CPU.
"""

import hashlib
import math
import secrets
import threading
import time
from contextlib import contextmanager

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import auth

WINDOW_SECONDS = 15 * 60
IP_MAX_FAILURES = 30
ACCOUNT_FREE_FAILURES = 5
DEVICE_FREE_FAILURES = 5
MAX_DELAY_SECONDS = 5 * 60
MAX_ROWS = 50_000

MAX_CONCURRENT_VERIFICATIONS = 4
VERIFICATION_WAIT_SECONDS = 10

DEVICE_COOKIE = "spoolify_device"
DEVICE_MAX_AGE = 365 * 24 * 3600
_DEVICE_SALT = "device.v1"

_verifications = threading.BoundedSemaphore(MAX_CONCURRENT_VERIFICATIONS)


def _now() -> float:
    return time.time()


def _key(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode("utf-8", "surrogatepass")).hexdigest()


def _account_key(username: str) -> str:
    return _key("account", username.strip().lower())


def _conn():
    conn = auth._auth_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS login_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            at REAL NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_login_failures_key_at ON login_failures(key, at)")
    return conn


def _failures(conn, key: str, since: float):
    count, latest, oldest = conn.execute(
        "SELECT COUNT(*), MAX(at), MIN(at) FROM login_failures WHERE key = ? AND at > ?", (key, since)
    ).fetchone()
    return count, latest, oldest


def _progressive_wait(count: int, latest: float | None, free: int, now: float) -> float:
    if count < free or latest is None:
        return 0.0
    delay = min(2 ** (count - free), MAX_DELAY_SECONDS)
    return max(0.0, latest + delay - now)


# ── Trusted devices ──────────────────────────────────────────────────────────────

def make_device_cookie(username: str) -> str:
    payload = {"u": username.strip().lower(), "n": secrets.token_urlsafe(16)}
    return URLSafeTimedSerializer(auth._secret_key()).dumps(payload, salt=_DEVICE_SALT)


def trusted_device(cookie: str | None, username: str) -> str | None:
    """Return the device id if the cookie is valid and was issued for this account."""
    if not cookie:
        return None
    try:
        payload = URLSafeTimedSerializer(auth._secret_key()).loads(cookie, salt=_DEVICE_SALT, max_age=DEVICE_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict) or payload.get("u") != username.strip().lower():
        return None
    nonce = payload.get("n")
    return nonce if isinstance(nonce, str) and nonce else None


# ── Limits ───────────────────────────────────────────────────────────────────────

def retry_after(ip: str, username: str, device: str | None) -> int:
    """Seconds the caller must wait before this attempt is allowed (0 = allowed now)."""
    now = _now()
    since = now - WINDOW_SECONDS
    conn = _conn()
    try:
        waits = []
        if device:
            # A device that has signed in before is limited on its own: neither failures
            # against the account nor others sharing its IP (NAT, proxies) can block it.
            count, latest, _ = _failures(conn, _key("device", device), since)
            waits.append(_progressive_wait(count, latest, DEVICE_FREE_FAILURES, now))
        else:
            ip_count, _, ip_oldest = _failures(conn, _key("ip", ip), since)
            if ip_count >= IP_MAX_FAILURES and ip_oldest is not None:
                waits.append(ip_oldest + WINDOW_SECONDS - now)
            count, latest, _ = _failures(conn, _account_key(username), since)
            waits.append(_progressive_wait(count, latest, ACCOUNT_FREE_FAILURES, now))
    finally:
        conn.close()
    wait = max(waits)
    return math.ceil(wait) if wait > 0 else 0


def record_failure(ip: str, username: str, device: str | None) -> None:
    now = _now()
    keys = [_key("ip", ip), _key("device", device) if device else _account_key(username)]
    conn = _conn()
    try:
        with conn:
            conn.executemany("INSERT INTO login_failures (key, at) VALUES (?, ?)", [(k, now) for k in keys])
            conn.execute("DELETE FROM login_failures WHERE at <= ?", (now - WINDOW_SECONDS,))
            excess = conn.execute("SELECT COUNT(*) FROM login_failures").fetchone()[0] - MAX_ROWS
            if excess > 0:
                conn.execute(
                    "DELETE FROM login_failures WHERE id IN (SELECT id FROM login_failures ORDER BY id LIMIT ?)",
                    (excess,),
                )
    finally:
        conn.close()


def clear_device(device: str | None) -> None:
    """A successful sign-in on a trusted device clears that device's own failures."""
    if not device:
        return
    conn = _conn()
    try:
        with conn:
            conn.execute("DELETE FROM login_failures WHERE key = ?", (_key("device", device),))
    finally:
        conn.close()


@contextmanager
def verification_slot():
    """Bound concurrent password checks; yields False if no slot became free in time."""
    acquired = _verifications.acquire(timeout=VERIFICATION_WAIT_SECONDS)
    try:
        yield acquired
    finally:
        if acquired:
            _verifications.release()
