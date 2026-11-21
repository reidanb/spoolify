"""
Frontend hardening tests for C-04: security headers on every response, a static
policy check that pages only load same-origin assets that exist, and integrity of the
vendored third-party files. XSS escaping itself is exercised by tests/js/.
"""

import hashlib
import pathlib
import re
from html.parser import HTMLParser

import pytest

import api

FRONTEND = pathlib.Path(__file__).resolve().parent.parent / "frontend"
PAGES = sorted(p.name for p in FRONTEND.glob("*.html"))


class _AssetCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []          # (src or None, has_inline_body)
        self.links = []
        self.handlers = []
        self._in_inline_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.handlers += [name for name in attrs if name.startswith("on")]
        if tag == "script":
            self.scripts.append(attrs.get("src"))
            self._in_inline_script = "src" not in attrs
        elif tag == "link" and attrs.get("href"):
            self.links.append(attrs["href"])
        for name in ("src", "href", "action"):
            value = attrs.get(name) or ""
            if value.strip().lower().startswith("javascript:"):
                self.handlers.append(f"{name}=javascript:")

    def handle_data(self, data):
        if self._in_inline_script and data.strip():
            self.handlers.append("inline <script> body")

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_inline_script = False


def _parse(page):
    collector = _AssetCollector()
    collector.feed((FRONTEND / page).read_text(encoding="utf-8"))
    return collector


def _css_urls():
    for css in FRONTEND.rglob("*.css"):
        for ref in re.findall(r"url\(\s*['\"]?([^'\")]+)", css.read_text(encoding="utf-8")):
            yield css, ref


@pytest.mark.parametrize("page", PAGES)
def test_page_has_no_inline_script_or_handlers(page):
    """CSP forbids inline script; any regression here would break the page under CSP."""
    collector = _parse(page)
    assert collector.handlers == []
    assert all(src for src in collector.scripts), f"inline <script> in {page}"


@pytest.mark.parametrize("page", PAGES)
def test_page_assets_are_same_origin_and_exist(page, client):
    collector = _parse(page)
    for ref in [*collector.scripts, *collector.links]:
        assert ref.startswith("/frontend/"), f"{page} loads non-local asset {ref}"
        path = ref.split("?", 1)[0]
        assert (FRONTEND / path.removeprefix("/frontend/")).is_file(), f"{page}: missing {ref}"
        assert client.get(path).status_code == 200


def test_stylesheet_urls_are_relative_and_exist():
    refs = list(_css_urls())
    assert refs, "expected self-hosted font references"
    for css, ref in refs:
        assert not re.match(r"^[a-z]+:", ref) and not ref.startswith("//"), f"{css.name} loads {ref}"
        assert (css.parent / ref).is_file(), f"{css.name}: missing {ref}"


def test_first_party_scripts_make_no_third_party_requests():
    for script in FRONTEND.glob("*.js"):
        assert not re.search(r"https?://", script.read_text(encoding="utf-8")), script.name


def test_vendored_files_match_recorded_hashes():
    manifest = (FRONTEND / "vendor" / "VENDOR.md").read_text(encoding="utf-8")
    recorded = dict((name, digest) for digest, name in re.findall(r"^([0-9a-f]{64})  (\S+)$", manifest, re.M))
    vendored = sorted(str(p.relative_to(FRONTEND / "vendor")).replace("\\", "/")
                      for p in (FRONTEND / "vendor").rglob("*") if p.suffix in {".js", ".woff2"})
    assert sorted(recorded) == vendored
    for name, digest in recorded.items():
        assert hashlib.sha256((FRONTEND / "vendor" / name).read_bytes()).hexdigest() == digest, name


class TestSecurityHeaders:
    def _assert_hardened(self, response, csp=True):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        if csp:
            assert response.headers["content-security-policy"] == api.CONTENT_SECURITY_POLICY

    def test_policy_forbids_inline_and_foreign_scripts(self):
        directives = dict(d.split(" ", 1) for d in api.CONTENT_SECURITY_POLICY.split("; "))
        assert directives["script-src"] == "'self'"
        assert directives["default-src"] == "'self'"
        assert directives["object-src"] == "'none'"
        assert directives["frame-ancestors"] == "'none'"

    @pytest.mark.parametrize("path", ["/login", "/setup", "/health", "/frontend/html.js", "/does-not-exist"])
    def test_public_responses(self, client, path):
        self._assert_hardened(client.get(path, follow_redirects=False))

    @pytest.mark.parametrize("path", ["/", "/dashboard", "/wrapped", "/stats", "/auth/me"])
    def test_authenticated_responses(self, signed_in, path):
        self._assert_hardened(signed_in("alice").get(path, follow_redirects=False))

    def test_error_and_redirect_responses(self, client):
        self._assert_hardened(client.get("/stats"))                          # 401
        self._assert_hardened(client.get("/dashboard", follow_redirects=False))  # 302

    @pytest.mark.parametrize("headers", [
        {"origin": "https://other.example"},
        {"origin": "null"},
        {"sec-fetch-site": "same-site"},
        {"sec-fetch-site": "cross-site"},
    ])
    def test_cross_origin_logout_is_denied(self, signed_in, headers):
        client = signed_in("alice")
        assert client.post("/auth/logout", headers=headers).status_code == 403
        assert client.get("/auth/me").status_code == 200

    def test_private_api_responses_are_not_cacheable(self, signed_in):
        client = signed_in("alice")
        assert client.get("/auth/me").headers["cache-control"] == "no-store"

    def test_same_origin_logout_behind_tls_proxy(self, signed_in):
        client = signed_in("alice")
        response = client.post(
            "/auth/logout", headers={"origin": "https://testserver", "sec-fetch-site": "same-origin"}, follow_redirects=False,
        )
        assert response.status_code == 302
        assert client.get("/auth/me").status_code == 401

    @pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"])
    def test_api_docs_are_disabled_by_default(self, client, path):
        response = client.get(path)
        assert response.status_code == 404
        self._assert_hardened(response)
