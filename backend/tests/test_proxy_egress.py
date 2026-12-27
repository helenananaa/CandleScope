from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import settings
from app.proxy_subscriptions import egress


class Response:
    def __init__(self, data, status=200):
        self.content = self
        self.data = data
        self.status = status

    async def iter_chunked(self, size):
        yield self.data[:4]
        yield self.data[4:]


@pytest.mark.anyio
async def test_egress_probe_is_local_only_uses_explicit_routes_and_returns_ids(monkeypatch):
    seen = []
    replies = [Response(b"1.1.1.1\n"), Response(b"::ffff:1.1.1.1"), Response(b"2606:4700:4700::1111"),
               Response(b"127.0.0.1"), Response(b"8.8.8.8", 302), Response(b"8.8.8.8" + b" " * 80),
               Response(b"not an address"), TimeoutError(), Response(b"10.0.0.1"), Response(b"ff00::1")]
    routes = [{"id": str(i), "url": f"http://user:private@localhost:{8100+i}"} for i in range(len(replies))]
    draft = {"mode": "pool", "routes": [*routes, {"id": "off", "enabled": False, "url": "http://localhost:9090"}]}

    @asynccontextmanager
    async def get(session, url, *, proxy, allow_redirects):
        assert url == "https://api64.ipify.org" and allow_redirects is False
        assert not session.trust_env
        seen.append(proxy)
        reply = replies[int(proxy.rsplit(":", 1)[1]) - 8100]
        if isinstance(reply, Exception):
            raise reply
        yield reply

    monkeypatch.setattr(egress.aiohttp.ClientSession, "get", get)
    app = FastAPI()
    app.include_router(settings.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        path = "/settings/proxy/egress-groups"
        denied = await client.post(path, json=draft, headers={"origin": "https://other.invalid"})
        assert denied.status_code == 403 and not seen
        assert (await client.post(path, json={"mode": "system"})).status_code == 400
        result = await client.post(path, json=draft)
    assert result.status_code == 200
    assert result.json() == {"groups": [["0", "1"], ["2"]]}
    assert sorted(seen) == sorted(r["url"] for r in routes)


@pytest.mark.anyio
async def test_egress_managed_draft_closes_on_error_without_replacing_live_pool(monkeypatch):
    original = settings.managed.active
    closed = []

    class Draft:
        def __init__(self, store):
            self.active = self

        def activate(self, routes):
            assert len(routes) == 1

        def resolve(self, url):
            return "http://localhost:8100"

        def close(self):
            closed.append(True)

    async def fail(routes):
        assert routes[0]["url"] == "http://localhost:8100"
        raise RuntimeError("test")

    monkeypatch.setattr(settings, "ManagedRoutes", Draft)
    monkeypatch.setattr(settings, "detect_egress_groups", fail)
    with pytest.raises(RuntimeError, match="test"):
        await settings._probe_egress([{"id": "a", "url": "mihomo://test", "enabled": True}])
    assert closed == [True]
    assert settings.managed.active is original
