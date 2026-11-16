"""
Server-side session tests (C-07).

Revocation events and their scope:
- POST /auth/logout:       this session only; other devices stay signed in.
- POST /auth/logout-all:   every session of the account.
- password reset:          every session of the account.
- revoke-sessions (CLI):   every session of one account, or of all accounts.
- account removed:         its sessions stop working.
In every case a captured cookie must be rejected afterwards, including by the upload
routes, which check the session before reading a request body.
"""

import sqlite3
import sys

import pytest
from itsdangerous import URLSafeTimedSerializer

import auth
import entrypoint
from factories import DEFAULT_PASSWORD, build_zip, sample_history, zip_upload


def _replay(make_client, token, path="/auth/me"):
    """Present a captured cookie from a brand-new client (an attacker's browser)."""
    attacker = make_client()
    attacker.cookies.set(auth.SESSION_COOKIE, token)
    return attacker.get(path) if path != "/onboarding/import-zip" else attacker.post(
        path, files=zip_upload(build_zip(sample_history())))


class TestIndividualLogout:
    def test_logged_out_token_cannot_be_reused(self, signed_in, make_client):
        alice = signed_in("alice")
        token = alice.cookies[auth.SESSION_COOKIE]
        assert alice.post("/auth/logout", follow_redirects=False).status_code == 302
        assert _replay(make_client, token).status_code == 401
        assert _replay(make_client, token, "/onboarding/import-zip").status_code == 401

    def test_logout_leaves_other_devices_signed_in(self, signed_in):
        laptop, phone = signed_in("alice"), signed_in("alice")
        laptop.post("/auth/logout", follow_redirects=False)
        assert phone.get("/auth/me").json() == {"username": "alice"}

    def test_logout_without_a_session_is_harmless(self, client):
        response = client.post("/auth/logout", follow_redirects=False)
        assert response.status_code == 302


class TestGlobalLogout:
    def test_logout_all_revokes_every_session_of_the_account_only(self, signed_in, make_client):
        laptop, phone = signed_in("alice"), signed_in("alice")
        bob = signed_in("bob")
        tokens = [laptop.cookies[auth.SESSION_COOKIE], phone.cookies[auth.SESSION_COOKIE]]

        response = phone.post("/auth/logout-all", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"
        for token in tokens:
            assert _replay(make_client, token).status_code == 401
        assert bob.get("/auth/me").json() == {"username": "bob"}
        assert signed_in("alice").get("/auth/me").status_code == 200  # signing in again works

    def test_logout_all_requires_a_session(self, client):
        assert client.post("/auth/logout-all").status_code == 401

    def test_password_reset_revokes_every_session(self, signed_in, make_client):
        laptop, phone = signed_in("alice"), signed_in("alice")
        tokens = [laptop.cookies[auth.SESSION_COOKIE], phone.cookies[auth.SESSION_COOKIE]]
        auth.reset_password("alice", "a brand new password")
        for token in tokens:
            assert _replay(make_client, token).status_code == 401
        assert signed_in("alice", "a brand new password").get("/auth/me").status_code == 200

    def test_failed_password_reset_revokes_nothing(self, signed_in):
        alice = signed_in("alice")
        with pytest.raises(auth.CredentialError):
            auth.reset_password("alice", "short")
        assert not auth.reset_password("nobody", "a brand new password")
        assert alice.get("/auth/me").status_code == 200

    def test_cli_reset_password_revokes_sessions(self, signed_in, make_client, monkeypatch, capsys):
        token = signed_in("alice").cookies[auth.SESSION_COOKIE]
        monkeypatch.setattr("getpass.getpass", lambda prompt="": "a brand new password")
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", "reset-password", "alice"])
        entrypoint.main()
        assert "all of their sessions were signed out" in capsys.readouterr().out
        assert _replay(make_client, token).status_code == 401

    @pytest.mark.parametrize("target", ["alice", "--all-users"])
    def test_cli_revoke_sessions(self, signed_in, make_client, monkeypatch, capsys, target):
        alice_token = signed_in("alice").cookies[auth.SESSION_COOKIE]
        bob = signed_in("bob")
        monkeypatch.setattr(sys, "argv", ["entrypoint.py", "revoke-sessions", target])
        entrypoint.main()
        assert "Signed out" in capsys.readouterr().out
        assert _replay(make_client, alice_token).status_code == 401
        assert bob.get("/auth/me").status_code == (401 if target == "--all-users" else 200)


class TestSessionBinding:
    def test_signed_cookie_for_unknown_session_is_rejected(self, signed_in, make_client):
        """A valid signature alone is not enough: the session must exist server-side."""
        signed_in("alice")
        forged = URLSafeTimedSerializer(auth._secret_key()).dumps({"u": "alice", "s": "made-up"}, salt=auth.SESSION_SALT)
        assert _replay(make_client, forged).status_code == 401

    def test_session_cannot_be_relabelled_to_another_account(self, signed_in, make_client):
        alice = signed_in("alice")
        signed_in("bob")
        _, session_id = auth._read_session_cookie(alice.cookies[auth.SESSION_COOKIE])
        relabelled = URLSafeTimedSerializer(auth._secret_key()).dumps({"u": "bob", "s": session_id}, salt=auth.SESSION_SALT)
        assert _replay(make_client, relabelled).status_code == 401

    def test_sessions_of_a_removed_account_stop_working(self, signed_in, make_client, isolated_env):
        token = signed_in("alice").cookies[auth.SESSION_COOKIE]
        with sqlite3.connect(isolated_env.data_dir / "auth.db") as conn:
            conn.execute("DELETE FROM users WHERE username = 'alice'")
        conn.close()
        assert _replay(make_client, token).status_code == 401

    def test_pre_upgrade_cookie_format_is_rejected(self, signed_in, make_client):
        """Cookies from before server-side sessions (a bare signed username) no longer work."""
        signed_in("alice")
        legacy = URLSafeTimedSerializer(auth._secret_key()).dumps("alice", salt="session")
        assert _replay(make_client, legacy).status_code == 401

    def test_only_a_hash_of_the_session_id_is_stored(self, signed_in, isolated_env):
        alice = signed_in("alice")
        _, session_id = auth._read_session_cookie(alice.cookies[auth.SESSION_COOKIE])
        raw = (isolated_env.data_dir / "auth.db").read_bytes()
        assert session_id.encode() not in raw
        assert auth._session_hash(session_id).encode() in raw

    def test_expired_sessions_are_rejected_and_pruned(self, signed_in, make_client, monkeypatch, isolated_env):
        token = signed_in("alice").cookies[auth.SESSION_COOKIE]
        real_now = auth._now()
        monkeypatch.setattr(auth, "_now", lambda: real_now + auth.SESSION_MAX_AGE + 60)
        assert _replay(make_client, token).status_code == 401  # server-side expiry, independent of the signature
        signed_in("alice")  # a new login prunes records that can no longer authenticate
        with sqlite3.connect(isolated_env.data_dir / "auth.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
        conn.close()


class TestCookieFlags:
    def test_secure_flag_is_opt_in(self, client, monkeypatch):
        auth.create_user("alice", DEFAULT_PASSWORD)
        login = {"username": "alice", "password": DEFAULT_PASSWORD}
        assert "secure" not in client.post("/auth/login", json=login).headers["set-cookie"].lower()
        monkeypatch.setenv("SPOOLIFY_COOKIE_SECURE", "1")
        cookie = client.post("/auth/login", json=login).headers["set-cookie"].lower()
        assert "; secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie
