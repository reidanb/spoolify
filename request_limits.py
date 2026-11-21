"""
Request body limits enforced before the application parses a body.

FastAPI parses multipart forms (spooling uploaded files to disk) before it resolves
dependencies such as authentication, so size and authentication checks inside an
endpoint come too late. This ASGI middleware runs first:

- Routes that require a session have the cookie checked before any body byte is read.
- A declared Content-Length above the route's limit is refused immediately.
- Bodies without a usable Content-Length (chunked transfer) or with an understated one
  are counted as they arrive, and reading stops as soon as the limit is exceeded.
"""

import json
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection


class _BodyTooLarge(Exception):
    pass


async def _send_json(send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            # The rest of an oversized body is never read, so the connection cannot be reused.
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


def _describe(limit: int) -> str:
    if limit >= 1024 * 1024:
        return f"{limit / (1024 * 1024):.0f} MB"
    return f"{limit} bytes"


class RequestBodyLimitMiddleware:
    """
    limit_for(path) -> maximum body size in bytes for that path.
    requires_session(path) -> True if the path must be authenticated before reading.
    session_valid(token) -> True if the session cookie value is valid.
    """

    def __init__(self, app, *, limit_for, requires_session, session_valid, cookie_name):
        self.app = app
        self.limit_for = limit_for
        self.requires_session = requires_session
        self.session_valid = session_valid
        self.cookie_name = cookie_name
        self.upload_slot = BoundedSemaphore(1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        upload = self.requires_session(path)
        if upload:
            token = HTTPConnection(scope).cookies.get(self.cookie_name)
            if not token or not await run_in_threadpool(self.session_valid, token):
                await _send_json(send, 401, "Not authenticated")
                return

        limit = self.limit_for(path)
        too_large = f"Request body is too large. Maximum is {_describe(limit)}."
        declared = dict(scope.get("headers", [])).get(b"content-length")
        if declared is not None:
            try:
                declared_length = int(declared)
            except ValueError:
                await _send_json(send, 400, "Invalid Content-Length header")
                return
            if declared_length > limit:
                await _send_json(send, 413, too_large)
                return

        if not upload:
            await self._read_limited_request(scope, receive, send, limit, too_large)
            return
        if not self.upload_slot.acquire(blocking=False):
            await _send_json(send, 503, "Another ZIP is being processed. Retry after it finishes.")
            return
        try:
            await self._read_limited_request(scope, receive, send, limit, too_large)
        finally:
            self.upload_slot.release()

    async def _read_limited_request(self, scope, receive, send, limit, too_large):
        state = {"received": 0, "exceeded": False, "response_started": False}

        async def limited_receive():
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    state["exceeded"] = True
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message):
            if state["exceeded"]:
                return  # Replace whatever error the app produced with a 413 below.
            if message["type"] == "http.response.start":
                state["response_started"] = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            # The app may let our exception escape directly or wrapped (e.g. in an
            # exception group); either way, only swallow it if the limit was exceeded.
            if not state["exceeded"]:
                raise
        if state["exceeded"] and not state["response_started"]:
            await _send_json(send, 413, too_large)
