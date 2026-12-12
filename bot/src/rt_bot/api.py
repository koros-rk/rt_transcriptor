"""Client of rt-server's /bot/* routes. All state and all rights are there; the bot keeps none."""

from __future__ import annotations

from urllib.parse import quote

import httpx


class ApiError(Exception):
    """The server refused (code = its short reason) or is not there (code = "offline")."""

    def __init__(self, code: str, status: int = 0):
        super().__init__(code)
        self.code, self.status = code, status


class Api:
    def __init__(self, url: str, key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.http = httpx.AsyncClient(base_url=url.rstrip("/"), headers={"X-RT-Bot-Key": key}, timeout=30, transport=transport)

    async def call(self, method: str, path: str, tg: int | None = None, **kw):
        headers = {**({"X-RT-Telegram": str(tg)} if tg else {}), **kw.pop("headers", {})}
        try:
            r = await self.http.request(method, "/bot" + path, headers=headers, **kw)
        except httpx.HTTPError as e:
            raise ApiError("offline") from e
        if r.is_success:
            return r.json() if "json" in r.headers.get("content-type", "") else r.text
        try:
            detail = r.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = None
        raise ApiError(detail if isinstance(detail, str) and r.status_code < 500 else "offline", r.status_code)

    async def me(self, tg):
        return await self.call("GET", "/me", tg)

    async def recordings(self, tg, what, page):
        return await self.call("GET", "/recordings", tg, params={"filter": what, "page": page})

    async def recording(self, tg, rid):
        return await self.call("GET", f"/recordings/{rid}", tg)

    async def transcript(self, tg, rid) -> str:
        return await self.call("GET", f"/recordings/{rid}/transcript", tg)

    async def upload(self, tg, name, data: bytes):
        return await self.call("POST", "/files", tg, content=data, headers={"X-File-Name": quote(name)}, timeout=700)

    async def events(self):
        return await self.call("GET", "/events", params={"wait": 25}, timeout=40)

    async def ack(self, ids: list[int]):
        return await self.call("POST", "/events/ack", json=ids)

    async def close(self):
        await self.http.aclose()
