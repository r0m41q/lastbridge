"""Subsonic requests whose client can disconnect while the app handles them.

TestClient cannot drop a connection mid-request, so these requests call the
full ASGI app (middleware included) directly. Create them inside the
TestClient portal, on the loop that owns the app's services.
"""

import asyncio
import json
from urllib.parse import urlencode


class SubsonicCall:
    """One /rest/<method> request, started when it is created.

    The connection stays open until the response is complete or the test
    calls disconnect(); either way the app then receives http.disconnect.
    """

    def __init__(self, app, key, method, *, post=False, **params):
        query = urlencode(
            {"apiKey": key, "v": "1.16.1", "c": "test", "f": "json"} | params
        ).encode()
        headers = [(b"host", b"testserver")]
        if post:
            headers += [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"content-length", str(len(query)).encode()),
            ]
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST" if post else "GET",
            "scheme": "http",
            "path": "/rest/" + method,
            "raw_path": b"/rest/" + method.encode(),
            "root_path": "",
            "query_string": b"" if post else query,
            "headers": headers,
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        }
        self.body = query if post else b""
        self.closed = asyncio.Event()
        self.sent = []
        self.task = asyncio.create_task(
            app(self.scope, self.receive, self.send)
        )

    def disconnect(self):
        self.closed.set()

    async def receive(self):
        if self.body is not None:
            body, self.body = self.body, None
            return {"type": "http.request", "body": body, "more_body": False}
        await self.closed.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        self.sent.append(message)
        if message["type"] == "http.response.body" and not message.get(
            "more_body"
        ):
            self.closed.set()

    async def finished(self, timeout=1.0):
        """Wait for the app to return; the app keeps running on timeout."""
        await asyncio.wait_for(asyncio.shield(self.task), timeout)
        return self

    @property
    def status(self):
        return next(
            m["status"]
            for m in self.sent
            if m["type"] == "http.response.start"
        )

    @property
    def content(self):
        return b"".join(
            m.get("body", b"")
            for m in self.sent
            if m["type"] == "http.response.body"
        )

    def subsonic(self):
        return json.loads(self.content)["subsonic-response"]
