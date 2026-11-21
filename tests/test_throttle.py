"""
Sign-in throttling tests (C-08).

Throttling must slow guessing from one client and from many clients against one
account, must not reveal which accounts exist, must not let an attacker lock the owner
out of their trusted devices, must never check a password while throttled, and must
keep its storage bounded and persistent.
"""

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

import auth
import throttle
from factories import DEFAULT_PASSWORD

LOGIN = "/auth/login"


@pytest.fixture
def clock(monkeypatch):
    """Controllable time for the throttle."""
    state = {"now": 1_800_000_000.0}
    monkeypatch.setattr(throttle, "_now", lambda: state["now"])

    def advance(seconds):
        state["now"] += seconds
    return advance


@pytest.fixture
def from_ip(app):
    """Factory for clients connecting from a given IP address."""
    clients = []

    def _client(ip):
        test_client = TestClient(app, client=(ip, 50000))
        clients.append(test_client)
        return test_client

    yield _client
    for test_client in clients:
        test_client.close()


@pytest.fixture
def alice():
    auth.create_user("alice", DEFAULT_PASSWORD)


def _attempt(test_client, username="alice", password="wrong password"):
    return test_client.post(LOGIN, json={"username": username, "password": password})


class TestSingleClient:
    def test_progressive_delay_after_free_attempts(self, alice, from_ip, clock):
        attacker = from_ip("203.0.113.5")
        assert [_attempt(attacker).status_code for _ in range(throttle.ACCOUNT_FREE_FAILURES)] == [401] * 5
        throttled = _attempt(attacker)
        assert throttled.status_code == 429
        assert throttled.headers["retry-after"] == "1"
        clock(1)
        assert _attempt(attacker).status_code == 401  # allowed again after the delay...
        assert _attempt(attacker).headers["retry-after"] == "2"  # ...and the next delay doubles

    def test_correct_password_is_not_checked_while_throttled(self, alice, from_ip, clock, monkeypatch):
        attacker = from_ip("203.0.113.5")
        for _ in range(throttle.ACCOUNT_FREE_FAILURES):
            _attempt(attacker)
        checks = []
        monkeypatch.setattr("api.verify_user", lambda *a: checks.append(a) or True)
        assert _attempt(attacker, password=DEFAULT_PASSWORD).status_code == 429
        assert checks == []  # no password oracle while throttled

    def test_delay_is_capped_so_accounts_are_never_locked(self, alice, from_ip, clock):
        """Slow guessing is allowed eventually; the owner is never locked out for long."""
        for i in range(25):
            _attempt(from_ip(f"198.51.100.{i}"))  # 25 different IPs: account limit, not IP limit
            clock(throttle.MAX_DELAY_SECONDS)
        assert int(_attempt(from_ip("198.51.100.200")).headers.get("retry-after", "0")) <= throttle.MAX_DELAY_SECONDS
        clock(throttle.MAX_DELAY_SECONDS)
        assert _attempt(from_ip("198.51.100.201"), password=DEFAULT_PASSWORD).status_code == 200

    def test_failures_expire_after_the_window(self, alice, from_ip, clock):
        attacker = from_ip("203.0.113.5")
        for _ in range(throttle.ACCOUNT_FREE_FAILURES):
            _attempt(attacker)
        assert _attempt(attacker).status_code == 429
        clock(throttle.WINDOW_SECONDS + 1)
        assert _attempt(attacker).status_code == 401


class TestDistributedAttempts:
    def test_many_ips_against_one_account_are_throttled(self, alice, from_ip, clock):
        statuses = [_attempt(from_ip(f"198.51.100.{i}")).status_code for i in range(20)]
        assert statuses[:throttle.ACCOUNT_FREE_FAILURES] == [401] * throttle.ACCOUNT_FREE_FAILURES
        assert 429 in statuses[throttle.ACCOUNT_FREE_FAILURES:]

    def test_one_ip_against_many_accounts_is_throttled(self, from_ip, clock):
        attacker = from_ip("203.0.113.9")
        statuses = [_attempt(attacker, username=f"user{i:03d}").status_code for i in range(throttle.IP_MAX_FAILURES + 5)]
        assert statuses[:throttle.IP_MAX_FAILURES] == [401] * throttle.IP_MAX_FAILURES
        assert set(statuses[throttle.IP_MAX_FAILURES:]) == {429}
        assert _attempt(from_ip("203.0.113.10"), username="user999").status_code == 401  # other IPs unaffected


class TestNoAccountEnumeration:
    def test_existing_and_unknown_accounts_are_throttled_identically(self, alice, from_ip, clock):
        def run(username, ip):
            client = from_ip(ip)
            responses = [_attempt(client, username=username) for _ in range(8)]
            return [(r.status_code, r.json(), r.headers.get("retry-after")) for r in responses]
        assert run("alice", "203.0.113.20") == run("nobody", "203.0.113.21")

    def test_attempted_usernames_are_not_stored(self, alice, from_ip, isolated_env):
        _attempt(from_ip("203.0.113.30"), username="hunter2-typed-into-username")
        assert b"hunter2-typed-into-username" not in (isolated_env.data_dir / "auth.db").read_bytes()


class TestTrustedDevices:
    def test_owner_keeps_access_from_trusted_device_during_an_attack(self, alice, from_ip, clock):
        owner = from_ip("192.0.2.10")
        assert _attempt(owner, password=DEFAULT_PASSWORD).status_code == 200
        assert throttle.DEVICE_COOKIE in owner.cookies

        for i in range(40):  # distributed attack, plus the owner's own IP saturated
            _attempt(from_ip(f"198.51.100.{i}"))
            _attempt(from_ip("192.0.2.10"))
        assert _attempt(from_ip("198.51.100.250")).status_code == 429   # a new, untrusted client
        assert _attempt(owner, password=DEFAULT_PASSWORD).status_code == 200  # the owner's device

    def test_trusted_device_is_limited_on_its_own(self, alice, from_ip, clock):
        owner = from_ip("192.0.2.10")
        _attempt(owner, password=DEFAULT_PASSWORD)
        statuses = [_attempt(owner).status_code for _ in range(throttle.DEVICE_FREE_FAILURES + 1)]
        assert statuses[-1] == 429

    def test_device_cookie_only_trusts_its_own_account(self, alice, from_ip, clock):
        auth.create_user("bob", DEFAULT_PASSWORD)
        shared = from_ip("192.0.2.11")
        _attempt(shared, password=DEFAULT_PASSWORD)  # trusted for alice
        for i in range(throttle.ACCOUNT_FREE_FAILURES):
            _attempt(from_ip(f"198.51.100.{i}"), username="bob")
        assert _attempt(shared, username="bob").status_code == 429  # not trusted for bob

    def test_forged_device_cookie_is_ignored(self, alice, from_ip, clock):
        for i in range(throttle.ACCOUNT_FREE_FAILURES):
            _attempt(from_ip(f"198.51.100.{i}"))
        attacker = from_ip("203.0.113.40")
        attacker.cookies.set(throttle.DEVICE_COOKIE, "forged.device.cookie", path="/auth")
        assert _attempt(attacker).status_code == 429

    def test_device_cookie_is_scoped_to_auth_routes(self, alice, from_ip):
        cookie = _attempt(from_ip("192.0.2.12"), password=DEFAULT_PASSWORD).headers.get_list("set-cookie")
        device = next(c for c in cookie if c.startswith(throttle.DEVICE_COOKIE)).lower()
        assert "path=/auth" in device and "httponly" in device and "samesite=lax" in device


class TestStorage:
    def test_rows_are_pruned_and_capped(self, from_ip, clock, monkeypatch, isolated_env):
        monkeypatch.setattr(throttle, "MAX_ROWS", 100)
        for i in range(120):
            throttle.record_failure(f"10.0.{i // 250}.{i % 250}", f"user{i}", None)
        assert self._rows(isolated_env) <= 100
        clock(throttle.WINDOW_SECONDS + 1)
        throttle.record_failure("10.9.9.9", "late", None)
        assert self._rows(isolated_env) == 2  # only the new failure's ip + account rows remain

    @staticmethod
    def _rows(isolated_env):
        conn = sqlite3.connect(isolated_env.data_dir / "auth.db")
        try:
            return conn.execute("SELECT COUNT(*) FROM login_failures").fetchone()[0]
        finally:
            conn.close()

    def test_throttle_survives_restart(self, alice, from_ip, clock):
        from test_persistence import _restart_application
        for i in range(throttle.ACCOUNT_FREE_FAILURES):
            _attempt(from_ip(f"198.51.100.{i}"))
        app = _restart_application()
        with TestClient(app, client=("198.51.100.99", 1)) as restarted:
            assert _attempt(restarted).status_code == 429


class TestCpuBound:
    def test_concurrent_password_checks_are_bounded(self, alice, app, monkeypatch):
        monkeypatch.setattr(throttle, "_verifications", threading.BoundedSemaphore(1))
        monkeypatch.setattr(throttle, "VERIFICATION_WAIT_SECONDS", 0.2)
        release = threading.Event()
        real_verify = auth.verify_user

        def slow_verify(username, password):
            release.wait(5)
            return real_verify(username, password)

        monkeypatch.setattr("api.verify_user", slow_verify)
        results = {}

        def first():
            with TestClient(app, client=("192.0.2.1", 1)) as c:
                results["first"] = _attempt(c, password=DEFAULT_PASSWORD).status_code

        thread = threading.Thread(target=first)
        thread.start()
        time.sleep(0.3)
        with TestClient(app, client=("192.0.2.2", 1)) as second:
            busy = _attempt(second, password=DEFAULT_PASSWORD)
        release.set()
        thread.join(10)
        assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
        assert results["first"] == 200
