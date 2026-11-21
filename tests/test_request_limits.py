"""
Request body limit tests (C-06): authentication and size are enforced before a body
is parsed, for declared (Content-Length) and streamed (chunked) bodies alike.

Three levels are exercised:
- raw ASGI calls, where a counting receive() shows exactly how much body was read;
- the TestClient;
- a real uvicorn server on a loopback port, driven over a socket.
"""

import asyncio
import select
import socket
import threading
import time

import pytest
import uvicorn
from uvicorn.protocols.http.flow_control import HIGH_WATER_LIMIT
from starlette.requests import Request

import api
import auth
from factories import DEFAULT_PASSWORD, build_zip, sample_history, zip_upload

UPLOAD = "/onboarding/import-zip"
BOUNDARY = "spoolifyboundary"
CHUNK = 16 * 1024
# One body message from uvicorn holds what it buffered before flow control paused reading:
# up to HIGH_WATER_LIMIT plus one transport read (asyncio reads up to 256 KiB at a time).
UVICORN_MAX_MESSAGE = HIGH_WATER_LIMIT + 256 * 1024


def _multipart_preamble():
    return (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; filename="export.zip"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode()


def _multipart_headers(extra=()):
    return [("content-type", f"multipart/form-data; boundary={BOUNDARY}"), *extra]


def _session_cookie(username="alice"):
    if not auth.user_exists(username):
        auth.create_user(username, DEFAULT_PASSWORD)
    return f"{auth.SESSION_COOKIE}={auth.make_session_token(username)}"


def call_asgi(path, *, headers=(), chunks=(), method="POST"):
    """Call the app directly; returns (status, json_detail, body_bytes_read, receive_calls)."""
    pending = iter(chunks)
    seen = {"calls": 0, "bytes": 0}
    upcoming = {"next": next(pending, None)}

    async def receive():
        seen["calls"] += 1
        body = upcoming["next"]
        if body is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        upcoming["next"] = next(pending, None)
        seen["bytes"] += len(body)
        return {"type": "http.request", "body": body, "more_body": upcoming["next"] is not None}

    messages = []

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    asyncio.run(api.app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], body, seen["bytes"], seen["calls"], dict(start["headers"])


@pytest.fixture
def small_upload_limit(monkeypatch):
    """Upload routes accept at most 64 KiB in total, so tests stay fast."""
    monkeypatch.setattr(api, "MAX_ZIP_UPLOAD_BYTES", 64 * 1024)
    monkeypatch.setattr(api, "MULTIPART_OVERHEAD_BYTES", 0)
    return 64 * 1024


def _filler(total):
    yield _multipart_preamble()
    sent = 0
    while sent < total:
        yield b"\0" * CHUNK
        sent += CHUNK


class TestBeforeAnyBodyIsRead:
    def test_unauthenticated_upload_is_refused_without_reading_the_body(self):
        status, body, read, calls, _ = call_asgi(UPLOAD, headers=_multipart_headers(), chunks=_filler(10 * CHUNK))
        assert status == 401
        assert b"Not authenticated" in body
        assert (read, calls) == (0, 0)

    def test_unauthenticated_huge_declared_upload_gets_401_not_413(self):
        headers = _multipart_headers([("content-length", str(50 * 1024 ** 3))])
        status, _, read, calls, _ = call_asgi(UPLOAD, headers=headers, chunks=_filler(CHUNK))
        assert status == 401
        assert calls == 0

    def test_invalid_session_cookie_is_refused_without_reading(self):
        headers = _multipart_headers([("cookie", f"{auth.SESSION_COOKIE}=forged.token.value")])
        status, _, _, calls, _ = call_asgi(UPLOAD, headers=headers, chunks=_filler(CHUNK))
        assert status == 401
        assert calls == 0

    def test_declared_oversized_upload_is_refused_without_reading(self, small_upload_limit):
        headers = _multipart_headers([("cookie", _session_cookie()), ("content-length", str(small_upload_limit + 1))])
        status, body, read, calls, response_headers = call_asgi(UPLOAD, headers=headers, chunks=_filler(10 * CHUNK))
        assert status == 413
        assert b"too large" in body
        assert calls == 0
        assert response_headers[b"connection"] == b"close"

    def test_invalid_content_length_is_rejected(self):
        status, _, _, calls, _ = call_asgi("/auth/login", headers=[("content-length", "lots")])
        assert status == 400
        assert calls == 0

    def test_busy_upload_is_refused_before_reading_and_slot_is_released(self, monkeypatch):
        import_started = threading.Event()
        allow_import = threading.Event()
        extract = api._extract_zip_json_files

        def wait_before_extract(upload):
            import_started.set()
            assert allow_import.wait(timeout=10)
            return extract(upload)

        monkeypatch.setattr(api, "_extract_zip_json_files", wait_before_extract)
        cookie = _session_cookie()
        headers = _multipart_headers([("cookie", cookie)])
        archive = build_zip(sample_history())
        multipart = _multipart_preamble() + archive + f"\r\n--{BOUNDARY}--\r\n".encode()
        results = []
        running = threading.Thread(target=lambda: results.append(call_asgi(UPLOAD, headers=headers, chunks=[multipart])))
        running.start()
        try:
            assert import_started.wait(timeout=5)
            status, _, read, calls, _ = call_asgi(UPLOAD, headers=headers, chunks=[multipart])
            assert (status, read, calls) == (503, 0, 0)
        finally:
            allow_import.set()
            running.join(timeout=10)
        assert results[0][0] == 200
        assert call_asgi(UPLOAD, headers=headers, chunks=[multipart])[0] == 200

    def test_form_parsing_never_starts_for_anonymous_uploads(self, app, monkeypatch):
        """Formerly the C-06 known-defect test: the multipart parser must not run at all."""
        from fastapi.testclient import TestClient
        parsed = {"count": 0}
        real_form = Request.form

        def counting_form(self, *args, **kwargs):
            parsed["count"] += 1
            return real_form(self, *args, **kwargs)

        monkeypatch.setattr(Request, "form", counting_form)
        with TestClient(app) as anonymous:
            response = anonymous.post(UPLOAD, files=zip_upload(build_zip(sample_history())))
        assert response.status_code == 401
        assert parsed["count"] == 0


class TestStreamedBodies:
    def test_chunked_upload_stops_reading_at_the_limit(self, small_upload_limit, isolated_env):
        headers = _multipart_headers([("cookie", _session_cookie())])
        status, body, read, _, _ = call_asgi(UPLOAD, headers=headers, chunks=_filler(100 * CHUNK))
        assert status == 413
        assert b"too large" in body
        assert small_upload_limit < read <= small_upload_limit + len(_multipart_preamble()) + CHUNK
        assert list(isolated_env.temp_dir.iterdir()) == []

    def test_understated_content_length_is_still_enforced(self, small_upload_limit):
        headers = _multipart_headers([("cookie", _session_cookie()), ("content-length", "1000")])
        status, _, read, _, _ = call_asgi(UPLOAD, headers=headers, chunks=_filler(100 * CHUNK))
        assert status == 413
        assert read <= small_upload_limit + len(_multipart_preamble()) + CHUNK

    def test_non_upload_routes_have_a_small_limit(self):
        chunks = [b'{"username": "alice", "password": "' + b"x" * CHUNK] * 100
        status, _, read, _, _ = call_asgi("/auth/login", headers=[("content-type", "application/json")], chunks=chunks)
        assert status == 413
        assert read <= api.MAX_REQUEST_BODY_BYTES + len(chunks[0])

    def test_rejections_carry_security_headers(self, small_upload_limit):
        headers = _multipart_headers([("cookie", _session_cookie()), ("content-length", str(small_upload_limit + 1))])
        *_, response_headers = call_asgi(UPLOAD, headers=headers)
        assert response_headers[b"content-security-policy"] == api.CONTENT_SECURITY_POLICY.encode()
        assert response_headers[b"x-content-type-options"] == b"nosniff"


class TestThroughTheClient:
    def test_oversized_upload_with_content_length(self, signed_in, small_upload_limit):
        response = signed_in("alice").post(UPLOAD, files=zip_upload(b"\0" * (small_upload_limit + 1)))
        assert response.status_code == 413
        assert response.json()["detail"].startswith("Request body is too large")

    def test_oversized_upload_streamed_without_content_length(self, signed_in, small_upload_limit):
        response = signed_in("alice").post(UPLOAD, content=_filler(10 * CHUNK), headers=dict(_multipart_headers()))
        assert response.status_code == 413

    def test_upload_within_the_limit_still_imports(self, signed_in, import_zip):
        response = import_zip(signed_in("alice"), sample_history())
        assert response.status_code == 200
        assert response.json()["totals"]["inserted"] == 6

    def test_oversized_json_body(self, client):
        response = client.post("/auth/login", content=b'{"username": "' + b"a" * (api.MAX_REQUEST_BODY_BYTES + 1) + b'"}',
                               headers={"content-type": "application/json"})
        assert response.status_code == 413


@pytest.fixture
def live_server(app):
    """Serve the app with uvicorn on a loopback port; records body bytes uvicorn handed to it."""
    consumed = {"bytes": 0}

    async def counting_app(scope, receive, send):
        async def counting_receive():
            message = await receive()
            consumed["bytes"] += len(message.get("body", b""))
            return message
        await app(scope, counting_receive, send)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(counting_app, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield sock.getsockname()[1], consumed
    server.should_exit = True
    thread.join(10)
    sock.close()


def _raw_request(port, head, body_chunks=(), chunked=False):
    """
    Send a request over a socket and return the response status. Like a real client,
    it watches for an early response while uploading and stops sending once one
    arrives: the server closes without draining the body, and data still in flight
    would otherwise make the close a TCP reset that discards the response.
    """
    response = b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(head.encode())
        try:
            for chunk in body_chunks:
                if select.select([conn], [], [], 0)[0]:
                    break
                conn.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" if chunked else chunk)
            else:
                if chunked:
                    conn.sendall(b"0\r\n\r\n")
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass
        try:
            while b"\r\n\r\n" not in response:
                data = conn.recv(4096)
                if not data:
                    break
                response += data
        except (ConnectionResetError, ConnectionAbortedError):
            pass
    # None means the connection was reset before any response could be read.
    return int(response.split(b" ", 2)[1]) if response else None


class TestRealServer:
    def _head(self, port, extra):
        lines = [f"POST {UPLOAD} HTTP/1.1", f"Host: 127.0.0.1:{port}",
                 f"Content-Type: multipart/form-data; boundary={BOUNDARY}", *extra]
        return "\r\n".join(lines) + "\r\n\r\n"

    def test_anonymous_huge_upload_is_answered_without_waiting_for_the_body(self, live_server):
        port, consumed = live_server
        head = self._head(port, [f"Content-Length: {50 * 1024 ** 3}"])
        started = time.monotonic()
        assert _raw_request(port, head) == 401
        assert time.monotonic() - started < 5
        assert consumed["bytes"] == 0

    def test_declared_oversized_upload(self, live_server, small_upload_limit):
        port, consumed = live_server
        head = self._head(port, [f"Cookie: {_session_cookie()}", f"Content-Length: {small_upload_limit + 1}"])
        assert _raw_request(port, head) == 413
        assert consumed["bytes"] == 0

    def test_chunked_oversized_upload(self, live_server, small_upload_limit, isolated_env):
        """
        The server must stop reading at the limit. Whether the client then sees the 413
        or a reset depends on TCP timing (the unread remainder makes the close a reset),
        so the assertion is on what the server consumed.
        """
        port, consumed = live_server
        head = self._head(port, [f"Cookie: {_session_cookie()}", "Transfer-Encoding: chunked"])
        status = _raw_request(port, head, _filler(200 * CHUNK), chunked=True)
        assert status in (413, None)
        # Reading stops at the first message past the limit, so the overshoot is bounded by
        # one uvicorn body message regardless of how large the upload is (3.2 MB here).
        assert small_upload_limit < consumed["bytes"] <= small_upload_limit + UVICORN_MAX_MESSAGE
        assert list(isolated_env.temp_dir.iterdir()) == []
