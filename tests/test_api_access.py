"""
Access-control regression tests.

Every route is discovered from the application itself, so a newly added endpoint is
covered automatically. Adding a public route requires a deliberate change to the
allowlist below.
"""

import json

import pytest
from fastapi.routing import APIRoute

from factories import sample_history

PUBLIC_ROUTES = {
    ("GET", "/health"),
    ("GET", "/login"),
    ("GET", "/setup"),
    ("POST", "/auth/setup"),
    ("POST", "/auth/login"),
    ("GET", "/auth/authentik"),
    ("GET", "/auth/authentik/callback"),
    ("POST", "/auth/logout"),
}
# HTML pages redirect unauthenticated visitors to /login instead of returning 401.
PAGE_ROUTES = {
    ("GET", "/"),
    ("GET", "/dashboard"),
    ("GET", "/wrapped"),
}


def _app_routes():
    import api
    return sorted(
        (method, route.path)
        for route in api.app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    )


PROTECTED_ROUTES = [r for r in _app_routes() if r not in PUBLIC_ROUTES | PAGE_ROUTES]


def test_route_inventory_is_known():
    """Fails when a route is added or removed, prompting review of its access rules."""
    assert set(_app_routes()) == PUBLIC_ROUTES | PAGE_ROUTES | set(PROTECTED_ROUTES)
    assert len(PROTECTED_ROUTES) == 18


@pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
def test_protected_route_requires_session(client, method, path):
    response = client.request(method, path)
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


@pytest.mark.parametrize("method,path", sorted(PAGE_ROUTES))
def test_page_route_redirects_anonymous_visitor_to_login(client, method, path):
    response = client.request(method, path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_health_is_public(client):
    assert client.get("/health").json()["status"] == "healthy"


class TestPageRouting:
    def test_home_shows_onboarding_until_data_exists(self, signed_in, import_zip):
        alice = signed_in("alice")
        empty = alice.get("/", follow_redirects=False)
        assert empty.status_code == 200
        assert "text/html" in empty.headers["content-type"]

        assert import_zip(alice, sample_history()).status_code == 200
        with_data = alice.get("/", follow_redirects=False)
        assert with_data.status_code == 302
        assert with_data.headers["location"] == "/dashboard"

        forced = alice.get("/?import=1", follow_redirects=False)
        assert forced.status_code == 200

    @pytest.mark.parametrize("path", ["/dashboard", "/wrapped"])
    def test_signed_in_pages_are_served(self, signed_in, path):
        response = signed_in("alice").get(path)
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]


class TestUserIsolation:
    ANALYTICS_GETS = [
        "/stats", "/top-artists", "/top-tracks", "/monthly", "/yearly", "/hourly",
        "/trends", "/dashboard-summary", "/dashboard-summary-filtered",
    ]

    def test_imported_history_is_visible_only_to_its_owner(self, signed_in, import_zip, isolated_env):
        alice = signed_in("alice")
        bob = signed_in("bob")
        assert import_zip(alice, sample_history()).status_code == 200

        assert alice.get("/stats").json()["data"]["overall"]["total_plays"] == 6
        assert bob.get("/stats").json()["data"]["overall"]["total_plays"] == 0
        for path in self.ANALYTICS_GETS:
            response = bob.get(path)
            assert response.status_code == 200, path
            assert "Artist A" not in response.text and "Morning Song" not in response.text, path
        assert bob.get("/api/wrapped").status_code == 404

        assert (isolated_env.data_dir / "alice" / "spoolify.db").is_file()

    def test_archive_username_field_cannot_redirect_import_to_another_account(self, signed_in, import_zip):
        """Entries carry Spotify's own 'username' field; it must never select the target account."""
        alice = signed_in("alice")
        bob = signed_in("bob")
        history = sample_history()
        for entries in history.values():
            for item in entries:
                item["username"] = "bob"
        response = import_zip(alice, history)
        assert response.status_code == 200
        assert response.json()["user"] == "alice"
        assert bob.get("/stats").json()["data"]["overall"]["total_plays"] == 0

    def test_path_import_ignores_user_field(self, signed_in, isolated_env):
        alice = signed_in("alice")
        bob = signed_in("bob")
        archive_dir = isolated_env.import_base / "export"
        archive_dir.mkdir()
        for name, entries in sample_history().items():
            (archive_dir / name.rsplit("/", 1)[-1]).write_text(json.dumps(entries), encoding="utf-8")

        response = alice.post("/onboarding/import", json={"path": str(archive_dir), "user": "bob"})
        assert response.status_code == 200
        assert response.json()["user"] == "alice"
        assert bob.get("/stats").json()["data"]["overall"]["total_plays"] == 0
        assert alice.get("/stats").json()["data"]["overall"]["total_plays"] == 6
