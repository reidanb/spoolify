"""
Known defects from the pre-deployment assessment, expressed as the behaviour we want.

Each test is a strict xfail referencing its finding ID. It fails today; when the
defect is fixed the test passes unexpectedly, which strict mode reports as a failure
until the marker is removed. Fix and marker removal therefore land together, and the
test then guards against regression.

Not covered here (needs a browser/JS harness): C-04 stored XSS in wrapped.html and
the C-10 frontend heatmap date shift.
"""

import json

import pytest
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer

import auth
from factories import DEFAULT_PASSWORD, SAMPLE_IMPORTABLE_ROWS, build_zip, entry, sample_history, zip_upload

LONG_PASSWORD = "p" * 73  # bcrypt 5.x refuses passwords longer than 72 bytes


def known_defect(finding, reason):
    return pytest.mark.xfail(reason=f"{finding}: {reason}", strict=True)


@pytest.fixture
def lenient_client(app):
    """Returns 500 responses instead of re-raising server exceptions into the test."""
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


# ── C-02: account names that the data layer cannot store ─────────────────────

@known_defect("C-02", "setup accepts usernames the data layer rejects, bricking the instance")
def test_setup_rejects_username_unusable_for_storage(lenient_client):
    response = lenient_client.post("/auth/setup", json={"username": "John Smith", "password": DEFAULT_PASSWORD})
    assert response.status_code == 400
    assert auth.user_count() == 0


@known_defect("C-02", "'..' passes validation and stores the database outside the data directory")
def test_setup_rejects_dot_segment_username(lenient_client):
    response = lenient_client.post("/auth/setup", json={"username": "..", "password": DEFAULT_PASSWORD})
    assert response.status_code == 400


# ── C-06: upload bodies are parsed before authentication ─────────────────────

@known_defect("C-06", "multipart bodies are spooled to disk before the session is checked")
def test_unauthenticated_upload_is_rejected_before_body_is_parsed(lenient_client, monkeypatch):
    from starlette.requests import Request
    parsed = {"count": 0}
    real_form = Request.form

    def counting_form(self, *args, **kwargs):
        parsed["count"] += 1
        return real_form(self, *args, **kwargs)

    monkeypatch.setattr(Request, "form", counting_form)
    response = lenient_client.post("/onboarding/import-zip", files=zip_upload(build_zip(sample_history())))
    assert response.status_code == 401
    assert parsed["count"] == 0


# ── C-07: session revocation (individual vs global) ──────────────────────────

@known_defect("C-07", "logout only deletes the cookie; the token itself stays valid for 30 days")
def test_logged_out_token_is_rejected(signed_in, make_client):
    alice = signed_in("alice")
    token = alice.cookies[auth.SESSION_COOKIE]
    alice.post("/auth/logout", follow_redirects=False)
    replay = make_client()
    replay.cookies.set(auth.SESSION_COOKIE, token)
    assert replay.get("/auth/me").status_code == 401


@known_defect("C-07", "a password reset does not invalidate existing sessions")
def test_password_reset_revokes_every_session(signed_in):
    laptop = signed_in("alice")
    phone = signed_in("alice")
    auth.reset_password("alice", "a brand new password")
    assert laptop.get("/auth/me").status_code == 401
    assert phone.get("/auth/me").status_code == 401


@known_defect("C-07", "sessions are not checked against existing accounts")
def test_session_for_nonexistent_account_is_rejected(signed_in, make_client):
    signed_in("alice")  # ensures the signing key exists
    ghost = URLSafeTimedSerializer(auth._secret_key()).dumps("ghost", salt="session")
    test_client = make_client()
    test_client.cookies.set(auth.SESSION_COOKIE, ghost)
    assert test_client.get("/auth/me").status_code == 401


# ── C-08: login hardening ────────────────────────────────────────────────────

@known_defect("C-08", "bcrypt 5 raises ValueError for >72-byte passwords, surfacing as a 500")
def test_overlong_password_at_setup_is_a_client_error(lenient_client):
    response = lenient_client.post("/auth/setup", json={"username": "alice", "password": LONG_PASSWORD})
    assert response.status_code in (400, 422)


@known_defect("C-08", "bcrypt 5 raises ValueError for >72-byte passwords, surfacing as a 500")
def test_overlong_password_at_login_is_rejected_not_500(lenient_client):
    auth.create_user("alice", DEFAULT_PASSWORD)
    response = lenient_client.post("/auth/login", json={"username": "alice", "password": LONG_PASSWORD})
    assert response.status_code in (400, 401, 422)


@known_defect("C-08", "no throttling of repeated failed logins")
def test_repeated_failed_logins_are_throttled(client):
    auth.create_user("alice", DEFAULT_PASSWORD)
    statuses = [
        client.post("/auth/login", json={"username": "alice", "password": f"guess {i}"}).status_code
        for i in range(20)
    ]
    assert 429 in statuses


# ── C-09 / C-19: malformed or unusual archive content ────────────────────────

def _import(test_client, files):
    return test_client.post("/onboarding/import-zip", files=zip_upload(build_zip(files)))


@known_defect("C-09", "an entry with an unparseable ts is stored and then breaks analytics")
def test_malformed_timestamp_does_not_break_analytics(signed_in, app):
    signed_in("alice")
    with TestClient(app, raise_server_exceptions=False) as alice:
        alice.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        history = sample_history()
        history["extra/Streaming_History_Audio_bad.json"] = [entry("not-a-timestamp", uri="spotify:track:bad")]
        assert _import(alice, history).status_code == 200
        for path in ("/dashboard-summary", "/trends", "/api/wrapped", "/stats"):
            assert alice.get(path).status_code == 200, path


@known_defect("C-09", "a null ts aborts the import with a generic 500")
def test_null_timestamp_entry_is_reported_not_fatal(signed_in, app):
    signed_in("alice")
    with TestClient(app, raise_server_exceptions=False) as alice:
        alice.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        history = sample_history()
        history["extra/Streaming_History_Audio_null.json"] = [entry(None, uri="spotify:track:null")]
        response = _import(alice, history)
        assert response.status_code == 200
        assert response.json()["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS


@known_defect("C-09", "a JSON file that is not a list fails the whole import without naming the file")
def test_non_list_json_file_is_identified(signed_in, app):
    signed_in("alice")
    with TestClient(app, raise_server_exceptions=False) as alice:
        alice.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
        history = {**sample_history(), "extra/Unexpected.json": {"not": "a list"}}
        response = _import(alice, history)
        assert response.status_code != 500
        assert "Unexpected.json" in response.text


@known_defect("C-19", "macOS AppleDouble files (__MACOSX/._*.json) fail the import")
def test_macos_resource_fork_files_are_ignored(signed_in):
    alice = signed_in("alice")
    history = {
        **sample_history(),
        "__MACOSX/Spotify Extended Streaming History/._Streaming_History_Audio_2023.json":
            b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \xff\xfe",
    }
    response = _import(alice, history)
    assert response.status_code == 200
    assert response.json()["totals"]["inserted"] == SAMPLE_IMPORTABLE_ROWS


# ── Analytics correctness ────────────────────────────────────────────────────

@known_defect("C-11", "a complete but quieter latest year is hidden from Wrapped as 'partial'")
def test_complete_quiet_year_is_available_in_wrapped(signed_in):
    alice = signed_in("alice")
    history = {
        "a.json": [entry(f"2022-{m:02d}-15T12:00:00Z", uri=f"spotify:track:y22{m}", ms_played=3_600_000)
                   for m in range(1, 13)],
        "b.json": [entry(f"2023-{m:02d}-15T12:00:00Z", uri=f"spotify:track:y23{m}", ms_played=600_000)
                   for m in range(1, 13)],
    }
    assert _import(alice, history).status_code == 200
    assert alice.get("/api/wrapped?year=2023").status_code == 200


@known_defect("C-28", "with exactly two comparable years the trend is 'increasing' even when listening fell")
def test_two_year_decline_is_not_reported_as_increasing(signed_in):
    alice = signed_in("alice")
    assert _import(alice, sample_history()).status_code == 200  # 2023: 14 min, 2024: 12 min
    assert alice.get("/trends").json()["data"]["trend"] != "increasing"


@known_defect("C-18", "a well-shaped but invalid month returns 500 instead of 400")
def test_invalid_month_is_a_client_error(lenient_client):
    auth.create_user("alice", DEFAULT_PASSWORD)
    lenient_client.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
    assert lenient_client.get("/dashboard-summary-filtered?start=2023-13").status_code == 400


@known_defect("C-21", "the dashboard's Artists tab reads a 'plays' field that /top-artists never returns")
def test_top_artists_include_play_counts(signed_in):
    alice = signed_in("alice")
    _import(alice, sample_history())
    top = alice.get("/top-artists").json()["data"]
    assert top[0]["plays"] == 2


# ── C-15: cross-account metadata ─────────────────────────────────────────────

@known_defect("C-15", "/users lists every account's data directory to any signed-in user")
def test_users_endpoint_does_not_reveal_other_accounts(signed_in):
    alice = signed_in("alice")
    _import(alice, sample_history())
    bob = signed_in("bob")
    response = bob.get("/users")
    assert response.status_code in (403, 404) or "alice" not in json.dumps(response.json())
