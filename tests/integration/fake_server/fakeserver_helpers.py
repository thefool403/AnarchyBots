"""Raw-httpx helpers shared by the fake-server tests (importable thanks to the conftest's sys.path tweak)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from AnarchyBots.testing.factories import make_png

if TYPE_CHECKING:
    from AnarchyBots.testing import FakeAnarchyServer, FakeBot

PREFIX = "/bot-api/v1"


class Api:
    """A tiny raw-httpx client bound to one bot token (synchronous MockTransport)."""

    def __init__(
        self, server: FakeAnarchyServer, bot: FakeBot | None, *, token: str | None = None
    ) -> None:
        headers = {}
        if token is not None or bot is not None:
            headers["Authorization"] = f"Bot {token if token is not None else bot.token}"  # type: ignore[union-attr]
        self.http = httpx.Client(
            transport=server.sync_transport(), base_url=server.base_url, headers=headers
        )

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.request(method, PREFIX + path, **kwargs)

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)

    def upload(
        self, path: str, data: bytes, *, method: str = "POST", ctype: str = "image/png"
    ) -> httpx.Response:
        return self.request(method, path, content=data, headers={"Content-Type": ctype})

    def media(self, data: bytes | None = None) -> str:
        """Upload an image through ``POST /media`` and return its URL."""
        res = self.upload("/media", data if data is not None else make_png())
        assert res.status_code == 200, res.text
        return str(res.json()["media"]["url"])

    def send(self, thread_id: str, **body: Any) -> httpx.Response:
        return self.post(f"/threads/{thread_id}/messages", json=body)

    def close(self) -> None:
        self.http.close()


def ok(res: httpx.Response) -> dict[str, Any]:
    """Assert a success envelope and return the parsed body."""
    assert res.status_code == 200, f"{res.status_code}: {res.text}"
    body: dict[str, Any] = res.json()
    assert body["anarchy:statuscode"] == 0
    return body


def err(res: httpx.Response, cause: str, *, status: int | None = None) -> dict[str, Any]:
    """Assert an error envelope with the given stable cause (and optionally the HTTP status)."""
    body: dict[str, Any] = res.json()
    assert body.get("anarchy:error") == cause, f"{res.status_code}: {res.text}"
    assert body["anarchy:statuscode"] != 0
    if status is not None:
        assert res.status_code == status
    return body
