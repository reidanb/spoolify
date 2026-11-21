"""
Analytics API contract tests against a small history with hand-computed aggregates
(see factories.sample_history).

Hour-of-day and date buckets are currently computed in UTC. These tests pin that
existing behaviour; the planned timezone work (C-10) will change the affected
expectations deliberately.
"""

from datetime import datetime

import pytest

from factories import sample_history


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
