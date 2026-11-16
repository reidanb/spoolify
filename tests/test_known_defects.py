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

import auth
from factories import DEFAULT_PASSWORD, build_zip, entry, sample_history, zip_upload

def known_defect(finding, reason):
    return pytest.mark.xfail(reason=f"{finding}: {reason}", strict=True)


@pytest.fixture
def lenient_client(app):
    """Returns 500 responses instead of re-raising server exceptions into the test."""
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


# ── C-08: login throttling ────────────────────────────────────────────────────

@known_defect("C-08", "no throttling of repeated failed logins")
def test_repeated_failed_logins_are_throttled(client):
    auth.create_user("alice", DEFAULT_PASSWORD)
    statuses = [
        client.post("/auth/login", json={"username": "alice", "password": f"guess {i}"}).status_code
        for i in range(20)
    ]
    assert 429 in statuses


# ── Shared helper ─────────────────────────────────────────────────────────────

def _import(test_client, files):
    return test_client.post("/onboarding/import-zip", files=zip_upload(build_zip(files)))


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
