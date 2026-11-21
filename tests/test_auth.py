"""
Authentication regression tests: first-run setup, login, logout, session cookies,
signing-key handling and password storage.

Behaviour that is known to be wrong is pinned as strict xfail in
test_known_defects.py rather than asserted here.
"""

import sqlite3

import bcrypt
import pytest
from itsdangerous import URLSafeTimedSerializer

import auth
from factories import DEFAULT_PASSWORD


def _set_cookie_header(response, name=auth.SESSION_COOKIE):
    headers = [v for k, v in response.headers.multi_items()
               if k.lower() == "set-cookie" and v.startswith(f"{name}=")]
    assert len(headers) == 1, headers
    return headers[0]


class TestFirstRunSetup:
    def test_fresh_instance_sends_visitors_to_setup(self, client):
        assert auth.user_count() == 0
        login = client.get("/login", follow_redirects=False)
        assert login.status_code == 302
        assert login.headers["location"] == "/setup"
        assert client.get("/setup").status_code == 200

    def test_setup_creates_account_and_signs_in(self, client, setup_token):
        response = client.post("/auth/setup", json={"username": "alice", "password": DEFAULT_PASSWORD, "setup_token": setup_token})
        assert response.status_code == 200
        assert response.json() == {"ok": True, "username": "alice"}
        assert auth.user_count() == 1
        assert client.get("/auth/me").json() == {"username": "alice"}

    def test_setup_trims_username(self, client, setup_token):
        response = client.post("/auth/setup", json={"username": "  alice  ", "password": DEFAULT_PASSWORD, "setup_token": setup_token})
        assert response.status_code == 200
        assert auth.user_exists("alice")
        assert not auth.user_exists("  alice  ")

    @pytest.mark.parametrize("credentials", [
        {"username": "   ", "password": DEFAULT_PASSWORD},
        {"username": "alice", "password": ""},
    ])
    def test_setup_rejects_blank_credentials(self, client, setup_token, credentials):
        assert client.post("/auth/setup", json={**credentials, "setup_token": setup_token}).status_code == 400
        assert auth.user_count() == 0

    def test_setup_is_closed_once_an_account_exists(self, client, make_client, setup_token):
        payload = {"username": "alice", "password": DEFAULT_PASSWORD, "setup_token": setup_token}
        assert client.post("/auth/setup", json=payload).status_code == 200

        intruder = make_client()
        # Even the (now consumed) setup token cannot create a second account.
        response = intruder.post("/auth/setup", json={**payload, "username": "mallory"})
        assert response.status_code == 403
        assert not auth.user_exists("mallory")
        assert auth.user_count() == 1

        page = intruder.get("/setup", follow_redirects=False)
        assert page.status_code == 302
        assert page.headers["location"] == "/login"

    def test_password_is_stored_as_bcrypt_hash(self, client, isolated_env, setup_token):
        client.post("/auth/setup", json={"username": "alice", "password": DEFAULT_PASSWORD, "setup_token": setup_token})
        with sqlite3.connect(isolated_env.data_dir / "auth.db") as conn:
            (stored,) = conn.execute("SELECT password_hash FROM users WHERE username = 'alice'").fetchone()
        assert stored.startswith("$2b$")
        assert DEFAULT_PASSWORD not in stored
        assert bcrypt.checkpw(DEFAULT_PASSWORD.encode(), stored.encode())


class TestLogin:
    def test_valid_credentials_set_session(self, client):
        auth.create_user("alice", DEFAULT_PASSWORD)
        response = client.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        assert response.status_code == 200
        assert client.get("/auth/me").json() == {"username": "alice"}

    @pytest.mark.parametrize("username,password", [
        ("alice", "wrong password"),
        ("nobody", DEFAULT_PASSWORD),
    ])
    def test_invalid_credentials_are_rejected_without_session(self, client, username, password):
        auth.create_user("alice", DEFAULT_PASSWORD)
        response = client.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 401
        # Same message for unknown user and wrong password: no account enumeration via the body.
        assert response.json() == {"detail": "Invalid username or password"}
        assert "set-cookie" not in response.headers
        assert client.get("/auth/me").status_code == 401

    def test_login_requires_json_content_type(self, client):
        """A cross-site HTML form post (form-encoded or text/plain) cannot drive login."""
        auth.create_user("alice", DEFAULT_PASSWORD)
        response = client.post(
            "/auth/login",
            content=f'{{"username": "alice", "password": "{DEFAULT_PASSWORD}"}}',
            headers={"Content-Type": "text/plain"},
        )
        assert response.status_code == 422
        assert "set-cookie" not in response.headers

    def test_signed_in_user_is_redirected_away_from_login(self, signed_in):
        alice = signed_in("alice")
        response = alice.get("/login", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/"

    def test_reset_password_replaces_credentials(self, client):
        auth.create_user("alice", DEFAULT_PASSWORD)
        assert auth.reset_password("alice", "a brand new password")
        assert not auth.verify_user("alice", DEFAULT_PASSWORD)
        assert auth.verify_user("alice", "a brand new password")
        assert not auth.reset_password("nobody", "irrelevant password")


class TestSessionCookie:
    def test_cookie_attributes(self, client):
        auth.create_user("alice", DEFAULT_PASSWORD)
        response = client.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        cookie = _set_cookie_header(response).lower()
        assert cookie.startswith(f"{auth.SESSION_COOKIE}=")
        assert "httponly" in cookie
        assert "samesite=lax" in cookie
        assert "path=/" in cookie
        assert f"max-age={auth.SESSION_MAX_AGE}" in cookie

    def test_missing_cookie_is_unauthenticated(self, client):
        assert client.get("/auth/me").status_code == 401

    def test_tampered_token_is_rejected(self, signed_in, make_client):
        token = signed_in("alice").cookies[auth.SESSION_COOKIE]
        payload, timestamp, signature = token.split(".")
        tampered_signature = signature[:5] + ("A" if signature[5] != "A" else "B") + signature[6:]
        # Replay from a fresh client: setting a cookie on a client that already holds one
        # adds a second cookie under another domain rather than replacing it.
        for forged in (f"{payload}.{timestamp}.{tampered_signature}", f"{payload}x.{timestamp}.{signature}"):
            attacker = make_client()
            attacker.cookies.set(auth.SESSION_COOKIE, forged)
            assert attacker.get("/auth/me").status_code == 401

    def test_token_signed_with_another_key_is_rejected(self, signed_in, make_client):
        signed_in("alice")
        forged = URLSafeTimedSerializer("not-the-server-key").dumps("alice", salt="session")
        attacker = make_client()
        attacker.cookies.set(auth.SESSION_COOKIE, forged)
        assert attacker.get("/auth/me").status_code == 401

    def test_token_with_wrong_salt_is_rejected(self, signed_in, make_client):
        signed_in("alice")
        forged = URLSafeTimedSerializer(auth._secret_key()).dumps("alice", salt="not-session")
        attacker = make_client()
        attacker.cookies.set(auth.SESSION_COOKIE, forged)
        assert attacker.get("/auth/me").status_code == 401

    def test_expired_token_is_rejected(self, signed_in, monkeypatch):
        alice = signed_in("alice")
        assert alice.get("/auth/me").status_code == 200
        monkeypatch.setattr(auth, "SESSION_MAX_AGE", -1)
        assert alice.get("/auth/me").status_code == 401


class TestLogout:
    def test_logout_clears_cookie_and_redirects_to_login(self, signed_in):
        alice = signed_in("alice")
        response = alice.post("/auth/logout", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"
        cookie = _set_cookie_header(response).lower()
        assert cookie.startswith(f"{auth.SESSION_COOKIE}=")
        assert "max-age=0" in cookie
        assert alice.get("/auth/me").status_code == 401

    def test_logout_ends_only_that_browser_session(self, signed_in):
        """
        Individual logout must not revoke the same user's other sessions. This guards
        against over-revocation when per-session logout is implemented (C-07).
        """
        laptop = signed_in("alice")
        phone = signed_in("alice")
        laptop.post("/auth/logout", follow_redirects=False)
        assert laptop.get("/auth/me").status_code == 401
        assert phone.get("/auth/me").json() == {"username": "alice"}


class TestSigningKey:
    def test_key_is_generated_once_and_persisted_in_data_dir(self, signed_in, isolated_env):
        key_file = isolated_env.data_dir / ".secret_key"
        assert not key_file.exists()
        alice = signed_in("alice")
        assert key_file.exists()
        first_key = key_file.read_text()
        assert len(first_key) == 64
        assert alice.get("/auth/me").status_code == 200
        assert auth._secret_key() == first_key
        assert key_file.read_text() == first_key

    def test_environment_key_takes_precedence_over_file(self, client, monkeypatch, isolated_env):
        monkeypatch.setenv("SPOOLIFY_SECRET_KEY", "key-from-environment")
        auth.create_user("alice", DEFAULT_PASSWORD)
        client.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        token = client.cookies[auth.SESSION_COOKIE]
        assert URLSafeTimedSerializer("key-from-environment").loads(token, salt=auth.SESSION_SALT)["u"] == "alice"
        assert not (isolated_env.data_dir / ".secret_key").exists()

    def test_rotating_the_key_invalidates_existing_sessions(self, signed_in, isolated_env):
        alice = signed_in("alice")
        (isolated_env.data_dir / ".secret_key").write_text("0" * 64)
        assert alice.get("/auth/me").status_code == 401
