"""
Test isolation for Spoolify.

The application modules read SPOOLIFY_DATA_DIR when they are imported, and call
load_dotenv(), which never overrides a variable that is already present in the
environment. Every SPOOLIFY_* variable is therefore pinned here, before any
application module is imported, so a developer's .env file or real data directory
can never be picked up by a test run. Each test then gets its own empty data
directory, import base and temp directory under pytest's tmp_path.
"""

import atexit
import os
import pathlib
import shutil
import tempfile
from types import SimpleNamespace

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SESSION_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="spoolify_tests_"))
atexit.register(shutil.rmtree, _SESSION_ROOT, ignore_errors=True)

for _name in [name for name in os.environ if name.startswith("SPOOLIFY_")]:
    del os.environ[_name]
os.environ.update({
    "SPOOLIFY_DATA_DIR": str(_SESSION_ROOT / "unused-default-data"),
    "SPOOLIFY_IMPORT_BASE": str(_SESSION_ROOT / "unused-default-import-base"),
    # Present-but-empty keeps load_dotenv() from filling these in from a .env file.
    "SPOOLIFY_SECRET_KEY": "",
    "SPOOLIFY_SETUP_TOKEN": "",
    "SPOOLIFY_USER": "",
    "SPOOLIFY_LOG_FILE": "",
    "SPOOLIFY_API_DOCS": "",
    "SPOOLIFY_AUTHENTIK_CLIENT_ID": "",
})

import auth  # noqa: E402
import db  # noqa: E402
from factories import DEFAULT_PASSWORD, build_zip, zip_upload  # noqa: E402


def _tree_snapshot(path):
    """Names, sizes and mtimes under path (metadata only; file contents are never read)."""
    if not path.exists():
        return None
    return sorted(
        (str(p.relative_to(path)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in path.rglob("*")
    )


@pytest.fixture(scope="session", autouse=True)
def repository_data_untouched():
    """Fail the run if anything under the repository's real data/ directory changes."""
    real_data = REPO_ROOT / "data"
    before = _tree_snapshot(real_data)
    yield
    assert _tree_snapshot(real_data) == before, "test run modified the repository data/ directory"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point all persistent state (databases, secret key, imports, staging) at tmp_path."""
    data_dir = tmp_path / "data"
    import_base = tmp_path / "import-base"
    temp_dir = tmp_path / "tmp"
    import_base.mkdir()
    temp_dir.mkdir()

    monkeypatch.setenv("SPOOLIFY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SPOOLIFY_IMPORT_BASE", str(import_base))
    monkeypatch.setenv("SPOOLIFY_SECRET_KEY", "")
    monkeypatch.setenv("SPOOLIFY_SETUP_TOKEN", "")
    monkeypatch.setattr(db, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(auth, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(auth, "AUTH_DB_PATH", str(data_dir / "auth.db"))
    # ZIP uploads are staged with tempfile.mkdtemp(); keep them inside the test's tmp_path
    # so cleanup can be asserted and nothing leaks into the system temp directory.
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))

    return SimpleNamespace(data_dir=data_dir, import_base=import_base, temp_dir=temp_dir)


@pytest.fixture
def setup_token():
    """The first-run setup token for the empty test instance."""
    return auth.ensure_setup_token()


@pytest.fixture
def app():
    import api
    return api.app


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def make_client(app):
    """Factory for additional independent browser sessions (separate cookie jars)."""
    from fastapi.testclient import TestClient
    clients = []

    def _make():
        test_client = TestClient(app)
        clients.append(test_client)
        return test_client

    yield _make
    for test_client in clients:
        test_client.close()


@pytest.fixture
def signed_in(make_client):
    """Factory: create an account (if needed) and return a client logged in as it."""

    def _signed_in(username="alice", password=DEFAULT_PASSWORD):
        if not auth.user_exists(username):
            assert auth.create_user(username, password)
        test_client = make_client()
        response = test_client.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return test_client

    return _signed_in


@pytest.fixture
def import_zip():
    """Upload a ZIP through the real onboarding import endpoint."""

    def _import(test_client, files, mode="historical_backfill"):
        return test_client.post(
            "/onboarding/import-zip",
            files=zip_upload(build_zip(files)),
            data={"mode": mode},
        )

    return _import
