"""
Regression tests for defects from the pre-deployment assessment.
"""

import pytest
from fastapi.testclient import TestClient

import auth
from factories import DEFAULT_PASSWORD, build_zip, entry, sample_history, zip_upload

@pytest.fixture
def lenient_client(app):
    """Returns 500 responses instead of re-raising server exceptions into the test."""
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


# ── Shared helper ─────────────────────────────────────────────────────────────

def _import(test_client, files):
    return test_client.post("/onboarding/import-zip", files=zip_upload(build_zip(files)))


# ── Analytics correctness ────────────────────────────────────────────────────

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


def test_two_year_decline_is_not_reported_as_increasing(signed_in):
    alice = signed_in("alice")
    assert _import(alice, sample_history()).status_code == 200  # 2023: 14 min, 2024: 12 min
    assert alice.get("/trends").json()["data"]["trend"] == "decreasing"


def test_invalid_month_is_a_client_error(lenient_client):
    auth.create_user("alice", DEFAULT_PASSWORD)
    lenient_client.post("/auth/login", json={"username": "alice", "password": DEFAULT_PASSWORD})
    assert lenient_client.get("/dashboard-summary-filtered?start=2023-13").status_code == 400


def test_top_artists_include_play_counts(signed_in):
    alice = signed_in("alice")
    _import(alice, sample_history())
    top = alice.get("/top-artists").json()["data"]
    assert top[0]["plays"] == 3


# ── C-15: cross-account metadata ─────────────────────────────────────────────

def test_users_endpoint_does_not_reveal_other_accounts(signed_in):
    alice = signed_in("alice")
    _import(alice, sample_history())
    bob = signed_in("bob")
    assert bob.get("/users").json() == {"users": []}
    assert alice.get("/users").json() == {"users": ["alice"]}
