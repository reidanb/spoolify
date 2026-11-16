"""
Account provisioning tests: first-run setup token, atomic creation of the first
account under concurrency, username and password policy, legacy compatibility,
and the create-user / reset-password CLI commands.

Resolves C-02 (unusable usernames), C-03 (unauthenticated first-run setup) and the
C-08 >72-byte password failure.
"""

import os
import sqlite3
import sys
import threading

import bcrypt
import pytest
from fastapi.testclient import TestClient

import auth
import db
import entrypoint
from factories import DEFAULT_PASSWORD


def _setup(test_client, token, username="alice", password=DEFAULT_PASSWORD):
    return test_client.post("/auth/setup", json={"username": username, "password": password, "setup_token": token})


class TestSetupToken:
    def test_setup_without_token_is_refused(self, client):
        response = client.post("/auth/setup", json={"username": "alice", "password": DEFAULT_PASSWORD})
        assert response.status_code == 403
        assert response.json() == {"detail": "A valid setup token is required"}
        assert auth.user_count() == 0

    @pytest.mark.parametrize("candidate", ["", "wrong-token", " "])
    def test_setup_with_wrong_token_is_refused(self, client, setup_token, candidate):
        assert _setup(client, candidate).status_code == 403
        assert auth.user_count() == 0

    def test_token_is_generated_once_and_kept_until_setup(self, isolated_env):
        token = auth.ensure_setup_token()
        token_file = isolated_env.data_dir / ".setup_token"
        assert token and len(token) >= 32
        assert token_file.read_text() == token
        assert auth.ensure_setup_token() == token  # stable across calls and restarts
        if os.name == "posix":
            assert (token_file.stat().st_mode & 0o777) == 0o600

    def test_token_is_discarded_after_setup(self, client, setup_token, isolated_env):
        assert _setup(client, setup_token).status_code == 200
        assert not (isolated_env.data_dir / ".setup_token").exists()
        assert auth.ensure_setup_token() is None

    def test_environment_token_takes_precedence(self, client, monkeypatch, isolated_env):
        monkeypatch.setenv("SPOOLIFY_SETUP_TOKEN", "operator-chosen-token")
        assert auth.ensure_setup_token() == "operator-chosen-token"
        assert not (isolated_env.data_dir / ".setup_token").exists()
        assert _setup(client, "operator-chosen-token").status_code == 200

    def test_cli_created_first_account_closes_setup(self, isolated_env):
        auth.ensure_setup_token()
        assert auth.create_user("alice", DEFAULT_PASSWORD)
        assert not (isolated_env.data_dir / ".setup_token").exists()
        assert auth.ensure_setup_token() is None

    def test_startup_notice_names_the_token_file_without_revealing_the_token(self, caplog, isolated_env):
        with caplog.at_level("WARNING"):
            entrypoint._announce_setup_token()
        token = (isolated_env.data_dir / ".setup_token").read_text()
        assert ".setup_token" in caplog.text
        assert token not in caplog.text

    def test_no_startup_notice_once_an_account_exists(self, caplog):
        auth.create_user("alice", DEFAULT_PASSWORD)
        with caplog.at_level("WARNING"):
            entrypoint._announce_setup_token()
        assert caplog.text == ""


class TestConcurrentSetup:
    WORKERS = 8

    def test_concurrent_setup_requests_create_exactly_one_account(self, app, setup_token):
        barrier = threading.Barrier(self.WORKERS)
        statuses = {}

        def attempt(i):
            with TestClient(app) as test_client:
                barrier.wait()
                statuses[i] = _setup(test_client, setup_token, username=f"user{i}").status_code

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(self.WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(statuses.values()) == [200] + [403] * (self.WORKERS - 1)
        assert auth.user_count() == 1

    def test_concurrent_first_user_creation_is_atomic(self, setup_token):
        """Exercises the transaction directly, bypassing the API's early count check."""
        barrier = threading.Barrier(self.WORKERS)
        results = []

        def attempt(i):
            barrier.wait()
            results.append(auth.create_first_user(f"user{i}", DEFAULT_PASSWORD))

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(self.WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert results.count(True) == 1
        assert auth.user_count() == 1


class TestUsernamePolicy:
    @pytest.mark.parametrize("username", [
        "John Smith", "..", ".", "...", ".hidden", "-dash", "alice.", "Alice", "ab", "a" * 33,
        "con", "nul.txt", "lpt1", "a/b", "a\\b", "aliée", "alice\x00",
    ])
    def test_setup_rejects_unusable_usernames(self, client, setup_token, username):
        """C-02: names that the storage layer cannot use safely are refused up front."""
        response = _setup(client, setup_token, username=username)
        assert response.status_code == 400
        assert auth.user_count() == 0
        with pytest.raises(auth.CredentialError):
            auth.create_user(username, DEFAULT_PASSWORD)

    @pytest.mark.parametrize("username", ["alice", "bob", "a.b-c_1", "123", "x" * 32])
    def test_accepted_usernames_work_end_to_end(self, signed_in, username, isolated_env):
        test_client = signed_in(username)
        assert test_client.get("/", follow_redirects=False).status_code == 200
        assert (isolated_env.data_dir / username / "spoolify.db").is_file()

    def test_names_are_unique_case_insensitively(self, isolated_env):
        """A legacy mixed-case account blocks a new lowercase twin (same folder on Windows/macOS)."""
        auth.user_count()  # create the schema
        with sqlite3.connect(isolated_env.data_dir / "auth.db") as conn:
            conn.execute("INSERT INTO users (username, password_hash) VALUES ('Alice', 'x')")
        assert auth.create_user("alice", DEFAULT_PASSWORD) is False

    def test_data_layer_refuses_dot_segments(self, isolated_env):
        for name in (".", "..", "..."):
            with pytest.raises(ValueError):
                db.get_db_path(name)
        assert not (isolated_env.data_dir.parent / "spoolify.db").exists()

    def test_data_layer_still_accepts_legacy_names(self, isolated_env):
        """Accounts created before the stricter policy keep their data directories."""
        path = db.get_db_path("Bob.Smith")
        assert os.path.dirname(path) == str(isolated_env.data_dir / "Bob.Smith")


class TestPasswordPolicy:
    @pytest.mark.parametrize("password,ok", [
        ("short", False),
        ("1234567", False),
        ("12345678", True),
        ("p" * 72, True),
        ("p" * 73, False),
        ("€" * 24, True),   # 72 bytes in UTF-8
        ("€" * 25, False),  # 75 bytes in UTF-8
    ])
    def test_setup_password_policy(self, client, setup_token, password, ok):
        response = _setup(client, setup_token, password=password)
        assert response.status_code == (200 if ok else 400)
        assert auth.user_count() == (1 if ok else 0)

    def test_overlong_password_at_login_is_rejected_not_500(self, app):
        """C-08: bcrypt 5 raises on >72-byte input; login must answer 401, not 500."""
        auth.create_user("alice", DEFAULT_PASSWORD)
        with TestClient(app, raise_server_exceptions=False) as test_client:
            response = test_client.post("/auth/login", json={"username": "alice", "password": "p" * 73})
        assert response.status_code == 401

    def test_legacy_hash_of_long_password_still_verifies(self, client, isolated_env):
        """Older bcrypt silently used the first 72 bytes; those accounts must keep working."""
        long_password = "legacy-" + "x" * 80
        legacy_hash = bcrypt.hashpw(long_password.encode()[:72], bcrypt.gensalt(4)).decode()
        auth.user_count()
        with sqlite3.connect(isolated_env.data_dir / "auth.db") as conn:
            conn.execute("INSERT INTO users (username, password_hash) VALUES ('Legacy.User', ?)", (legacy_hash,))
        assert client.post("/auth/login", json={"username": "Legacy.User", "password": long_password}).status_code == 200
        assert client.post("/auth/login", json={"username": "Legacy.User", "password": "legacy-wrong"}).status_code == 401

    def test_reset_password_enforces_policy(self):
        auth.create_user("alice", DEFAULT_PASSWORD)
        for bad in ("short", "p" * 73):
            with pytest.raises(auth.CredentialError):
                auth.reset_password("alice", bad)
        assert auth.verify_user("alice", DEFAULT_PASSWORD)

    def test_unknown_user_costs_a_bcrypt_check(self, monkeypatch):
        """Login timing should not reveal whether an account exists."""
        auth.create_user("alice", DEFAULT_PASSWORD)
        calls = []
        real_checkpw = bcrypt.checkpw
        monkeypatch.setattr(bcrypt, "checkpw", lambda pw, hashed: calls.append(1) or real_checkpw(pw, hashed))
        assert auth.verify_user("nobody", DEFAULT_PASSWORD) is False
        assert auth.verify_user("alice", "wrong password") is False
        assert len(calls) == 2


class TestCli:
    def _run(self, monkeypatch, argv, passwords):
        answers = iter(passwords)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", *argv])
        with pytest.raises(SystemExit) as exit_info:
            entrypoint.main()
            raise SystemExit(0)
        return exit_info.value.code

    def test_create_user(self, monkeypatch, capsys):
        assert self._run(monkeypatch, ["create-user", "carol"], [DEFAULT_PASSWORD] * 2) == 0
        assert "Account created for 'carol'" in capsys.readouterr().out
        assert auth.verify_user("carol", DEFAULT_PASSWORD)

    @pytest.mark.parametrize("argv,passwords,message", [
        (["create-user", "Carol Smith"], [], "Username must be"),
        (["create-user", "carol"], ["short", "short"], "at least 8"),
        (["create-user", "carol"], [DEFAULT_PASSWORD, "different password"], "do not match"),
    ])
    def test_create_user_rejects_bad_input(self, monkeypatch, capsys, argv, passwords, message):
        assert self._run(monkeypatch, argv, passwords) == 1
        assert message in capsys.readouterr().out
        assert auth.user_count() == 0

    def test_create_user_refuses_duplicate(self, monkeypatch, capsys):
        auth.create_user("carol", DEFAULT_PASSWORD)
        assert self._run(monkeypatch, ["create-user", "carol"], [DEFAULT_PASSWORD] * 2) == 1
        assert "already exists" in capsys.readouterr().out

    def test_reset_password_rejects_overlong_password(self, monkeypatch, capsys):
        auth.create_user("carol", DEFAULT_PASSWORD)
        assert self._run(monkeypatch, ["reset-password", "carol"], ["p" * 73] * 2) == 1
        assert "at most 72 bytes" in capsys.readouterr().out
        assert auth.verify_user("carol", DEFAULT_PASSWORD)
