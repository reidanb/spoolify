"""
Analytics API contract tests against a small history with hand-computed aggregates
(see factories.sample_history).

Hour-of-day and date buckets are currently computed in UTC. These tests pin that
existing behaviour; the planned timezone work (C-10) will change the affected
expectations deliberately.
"""

from contextlib import closing
from datetime import datetime

import pytest

from db import get_connection
from factories import sample_history
from playback import Observation, set_status, store_observation, utc_ms
from spotify_sync import played_track, prepare_database, store_events


@pytest.fixture
def alice(signed_in, import_zip):
    test_client = signed_in("alice")
    assert import_zip(test_client, sample_history()).status_code == 200
    return test_client


def _data(response):
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["schema_version"] == "2.0.0"
    datetime.fromisoformat(body["meta"]["generated_at"])
    return body["data"]


def test_stats(alice):
    data = _data(alice.get("/stats"))
    assert data["overall"] == {
        "total_minutes": 26, "total_minutes_exact": 26.0, "total_hours": 0.4, "total_plays": 6,
    }
    assert data["top_artists"] == [{"name": "Artist B", "minutes": 14}, {"name": "Artist A", "minutes": 12}]
    assert data["top_tracks"][0] == {"name": "Night Song", "artist": "Artist B", "minutes": 12}
    assert data["profile"]["primary_profile"] == "evening"
    assert data["profile"]["peak_hour"] == 21


def test_top_artists_and_tracks_respect_limit(alice):
    assert _data(alice.get("/top-artists?limit=1")) == [{"name": "Artist B", "minutes": 14, "plays": 3}]
    assert _data(alice.get("/top-tracks?limit=4")) == [
        {"name": "Night Song", "artist": "Artist B", "minutes": 12},
        {"name": "Morning Song", "artist": "Artist A", "minutes": 8},
        {"name": "Evening Song", "artist": "Artist A", "minutes": 4},
        {"name": "Afternoon Song", "artist": "Artist B", "minutes": 2},
    ]


@pytest.mark.parametrize("path", ["/top-artists", "/top-tracks"])
@pytest.mark.parametrize("limit", ["0", "101", "ten"])
def test_limit_is_validated(alice, path, limit):
    assert alice.get(f"{path}?limit={limit}").status_code == 422


def test_monthly_yearly_hourly(alice):
    assert _data(alice.get("/monthly")) == [
        {"month": "2023-03", "plays": 2, "minutes": 8},
        {"month": "2023-07", "plays": 2, "minutes": 6},
        {"month": "2024-02", "plays": 2, "minutes": 12},
    ]
    assert _data(alice.get("/yearly")) == [
        {"year": "2023", "plays": 4, "minutes": 14},
        {"year": "2024", "plays": 2, "minutes": 12},
    ]
    assert _data(alice.get("/hourly")) == [
        {"hour": 8, "plays": 2, "minutes": 8},
        {"hour": 13, "plays": 1, "minutes": 2},
        {"hour": 20, "plays": 1, "minutes": 4},
        {"hour": 21, "plays": 2, "minutes": 12},
    ]


def test_dashboard_summary(alice):
    data = _data(alice.get("/dashboard-summary"))
    totals = data["totals"]
    assert totals["total_plays"] == 6
    assert totals["unique_artists"] == 2
    assert totals["unique_tracks"] == 4
    assert totals["date_range"] == {"start": "2023-03-01T08:00:00Z", "end": "2024-02-11T21:00:00Z"}
    assert data["profile"]["primary"] == "evening"
    assert data["profile"]["primary_pct"] == 61.5
    assert data["profile"]["peak_hour"] == 21
    assert data["peaks"] == {"peak_month": "2024-02", "peak_year": 2023}
    assert data["insights"][0] == "Evening is your dominant listening period"


def test_dashboard_summary_filtered_to_one_year(alice):
    data = _data(alice.get("/dashboard-summary-filtered?start=2023-01&end=2023-12"))
    summary = data["summary"]
    assert summary["totals"]["total_plays"] == 4
    assert summary["totals"]["unique_artists"] == 2
    assert summary["totals"]["date_range"] == {"start": "2023-03-01T08:00:00Z", "end": "2023-07-16T13:00:00Z"}
    assert summary["profile"]["primary"] == "morning"
    assert summary["peaks"] == {"peak_month": "2023-03", "peak_year": "2023"}
    assert [m["month"] for m in data["monthly"]] == ["2023-03", "2023-07"]
    assert data["yearly"] == [{"year": "2023", "plays": 4, "minutes": 14}]
    assert data["top_artists"] == [{"name": "Artist A", "minutes": 12}, {"name": "Artist B", "minutes": 2}]


def test_dashboard_summary_filtered_end_month_is_inclusive(alice):
    data = _data(alice.get("/dashboard-summary-filtered?start=2024-02&end=2024-02"))
    assert data["summary"]["totals"]["total_plays"] == 2


@pytest.mark.parametrize("query", ["start=2023-1", "end=202312", "start=23-01-01"])
def test_dashboard_summary_filtered_rejects_malformed_months(alice, query):
    assert alice.get(f"/dashboard-summary-filtered?{query}").status_code == 400


def test_wrapped_defaults_to_latest_complete_year(alice):
    data = _data(alice.get("/api/wrapped"))
    assert data["year"] == 2024
    assert data["available_years"] == [2023, 2024]


def test_wrapped_for_specific_year(alice):
    response = alice.get("/api/wrapped?year=2023")
    data = _data(response)
    assert response.json()["meta"]["year"] == "2023"
    assert data["total_plays"] == 4
    assert data["total_minutes"] == 14
    assert data["top_artists"] == [{"artist": "Artist A", "minutes": 12}, {"artist": "Artist B", "minutes": 2}]
    assert data["peak_month"] == "03"
    assert data["streaks"] == {"longest": 2, "active_days": 4}
    assert data["skip_stats"]["skip_rate"] == 25.0
    assert data["skip_stats"]["most_skipped_tracks"] == [
        {"track": "Afternoon Song", "artist": "Artist B", "skips": 1},
    ]
    assert len(data["hourly_minutes"]) == 24
    assert data["milestones"]["first_track"]["track"] == "Morning Song"


def test_wrapped_unknown_year_is_404(alice):
    response = alice.get("/api/wrapped?year=1999")
    assert response.status_code == 404
    assert response.json() == {"detail": "Year 1999 not found"}


def test_trends(alice):
    data = _data(alice.get("/trends"))
    assert data["peak_year"] == 2023
    assert set(data["yearly_changes"]) == {"2023", "2024"}
    assert data["yearly_changes"]["2024"]["change_minutes"] == -2


class TestEmptyAccount:
    @pytest.fixture
    def bob(self, signed_in):
        return signed_in("bob")

    def test_endpoints_respond_with_empty_data(self, bob):
        assert _data(bob.get("/stats"))["overall"]["total_plays"] == 0
        assert _data(bob.get("/monthly")) == []
        assert _data(bob.get("/top-artists")) == []
        summary = _data(bob.get("/dashboard-summary"))
        assert summary["totals"]["total_plays"] == 0
        assert summary["totals"]["date_range"] == {"start": None, "end": None}
        assert _data(bob.get("/dashboard-summary-filtered?start=2020-01&end=2020-12"))["monthly"] == []

    def test_wrapped_without_data_is_404(self, bob):
        response = bob.get("/api/wrapped")
        assert response.status_code == 404
        assert response.json() == {"detail": "No data available"}


def test_live_duration_quality_in_dashboard_and_wrapped_is_account_scoped(alice, signed_in):
    start = int(datetime.fromisoformat("2023-08-01T00:00:00+00:00").timestamp() * 1000)
    with closing(get_connection("alice")) as conn:
        prepare_database(conn)
        for seconds in range(0, 61, 15):
            store_observation(conn, Observation(start + seconds * 1000, "playing", 15000,
                                               "dev", "spotify:track:estimated", "Active song", progress_ms=seconds * 1000))
        store_events(conn, [played_track({"played_at": "2023-08-01T00:02:00Z", "track": {"uri": "spotify:track:unknown"}})])
        with conn:
            set_status(conn, heartbeat=utc_ms(), worker_state="running")

    overview = _data(alice.get("/dashboard-summary"))
    assert overview["totals"]["total_minutes_exact"] == 27
    assert overview["duration_quality"] == {"recorded_ms": 1_560_000, "estimated_ms": 60_000, "unknown_plays": 1}
    assert overview["spotify_sync"]["worker_health"] == "running"
    august = _data(alice.get("/dashboard-summary-filtered?start=2023-08&end=2023-08"))["summary"]
    assert august["duration_quality"] == {"recorded_ms": 0, "estimated_ms": 60_000, "unknown_plays": 1}
    wrapped = _data(alice.get("/api/wrapped?year=2023"))
    assert wrapped["total_minutes"] == 15
    assert wrapped["duration_quality"] == {"recorded_ms": 840_000, "estimated_ms": 60_000, "unknown_plays": 1}
    assert wrapped["skip_stats"]["skip_rate"] == 25.0

    bob = signed_in("bob")
    other = _data(bob.get("/dashboard-summary"))
    assert not other["spotify_sync"].get("heartbeat")
    assert other["duration_quality"]["estimated_ms"] == 0

def test_archive_reminder_is_account_specific_and_import_tracks_coverage(signed_in, import_zip, monkeypatch):
    from archive_refresh import DAY_MS
    from factories import entry

    now = 1_800_000_000_000
    monkeypatch.setattr("archive_refresh.utc_ms", lambda: now)
    alice = signed_in("alice")
    bob = signed_in("bob")
    before = _data(alice.get("/dashboard-summary"))["archive_status"]
    assert before["covered_until_ms"] is None
    assert before["show_reminder"] is True
    snoozed = _data(alice.post("/archive-reminder", json={"action": "snooze"}))
    assert snoozed["hidden_until_ms"] == now + 30 * DAY_MS and not snoozed["show_reminder"]
    assert _data(bob.get("/dashboard-summary"))["archive_status"]["show_reminder"] is True

    history = {"Streaming_History_Audio_2026_0.json": [entry("2026-12-15T09:00:00Z", uri="spotify:track:one"), {
        "ts": "2026-12-21T11:00:00Z", "spotify_episode_uri": "spotify:episode:example",
    }]}
    response = import_zip(alice, history)
    assert response.status_code == 200, response.text
    status = _data(alice.get("/dashboard-summary"))["archive_status"]
    expected = int(datetime.fromisoformat("2026-12-21T11:00:00+00:00").timestamp() * 1000)
    assert status["covered_until_ms"] == expected
    assert status["last_import_ms"] == status["last_reconciled_ms"] == now
    assert status["hidden_until_ms"] is None and not status["show_reminder"]
    assert status["refresh_due_ms"] == expected + 120 * DAY_MS

    dismissed = _data(alice.post("/archive-reminder", json={"action": "dismiss"}))
    assert dismissed["hidden_until_ms"] == now + 120 * DAY_MS
    assert import_zip(alice, history).status_code == 200
    after = _data(alice.get("/dashboard-summary"))["archive_status"]
    assert after["covered_until_ms"] == expected and after["hidden_until_ms"] == dismissed["hidden_until_ms"]
    assert _data(bob.get("/dashboard-summary"))["archive_status"]["covered_until_ms"] is None
