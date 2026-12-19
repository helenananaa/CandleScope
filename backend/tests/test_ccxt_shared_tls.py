import asyncio
import shutil
import socket
import ssl
import sys

import aiohttp
import certifi
import pytest

from app.data_engine.ingestion.config import IngestionConfig
from app.exchanges.ccxt_ext import tls
from app.exchanges.ccxt_ext.binance_spot import CandleScopeBinanceSpot
from app.exchanges.ccxt_ext.binance_usdm import CandleScopeBinanceUSDM
from app.exchanges.ccxt_ext.catalog import get_ccxt_catalog_entry
from app.exchanges.ccxt_ext.generic import _create_exchange
from app.exchanges.ccxt_ext.okx import CandleScopeOkx, CandleScopeOkxSpot
from app.exchanges.ccxt_ext.runtime import close_ccxt_exchange


@pytest.fixture
def context_builds(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    monkeypatch.setattr(tls, "_contexts", {})
    builds: list[str | None] = []
    create_default_context = ssl.create_default_context

    def counting(*, cafile=None):
        builds.append(cafile)
        return create_default_context(cafile=cafile)

    monkeypatch.setattr(tls.ssl, "create_default_context", counting)
    return builds


def _generic(exchange_id: str, market_type: str, *, websocket: bool = False):
    return _create_exchange(
        get_ccxt_catalog_entry(exchange_id),
        IngestionConfig(proxy_mode="none"),
        market_type=market_type,
        websocket=websocket,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OKX session binding")
@pytest.mark.parametrize("client_type", [CandleScopeOkxSpot, CandleScopeOkx])
def test_okx_uses_an_ipv4_answer_if_the_windows_dual_stack_lookup_has_no_data(monkeypatch, client_type):
    calls = []
    answer = [{"host": "192.0.2.1"}]

    async def resolve(self, host, port, family):
        calls.append((host, port, family))
        if family == socket.AF_UNSPEC:
            raise socket.gaierror(11004, "getaddrinfo failed")
        return answer

    async def run():
        exchange = client_type({})
        try:
            exchange.open()
            resolver = exchange.tcp_connector._resolver
            assert await resolver.resolve("www.okx.com", 443, socket.AF_UNSPEC) is answer
        finally:
            await close_ccxt_exchange(exchange)

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)
    asyncio.run(run())
    assert calls == [("www.okx.com", 443, socket.AF_UNSPEC), ("www.okx.com", 443, socket.AF_INET)]


@pytest.mark.parametrize("family, code", [
    (socket.AF_UNSPEC, 11001), (socket.AF_UNSPEC, 11002),
    (socket.AF_INET, 11004), (socket.AF_INET6, 11004), (socket.AF_UNSPEC, 11004),
])
def test_windows_okx_resolver_propagates_dns_failures_without_repeating_them(monkeypatch, family, code):
    from app.exchanges.ccxt_ext.okx import _WindowsOkxResolver

    calls = []

    async def fail(self, host, port, family):
        calls.append(family)
        raise socket.gaierror(code if len(calls) == 1 else 11002, "failed")

    async def run():
        resolver = _WindowsOkxResolver()
        try:
            with pytest.raises(socket.gaierror) as failure:
                await resolver.resolve("www.okx.com", 443, family)
            retry = family == socket.AF_UNSPEC and code == 11004
            assert calls == ([family, socket.AF_INET] if retry else [family])
            assert failure.value.errno == (11002 if retry else code)
        finally:
            await resolver.close()

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", fail)
    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_windows_okx_resolver_keeps_successful_dual_stack_answers_and_cancellation(monkeypatch, cancel):
    from app.exchanges.ccxt_ext.okx import _WindowsOkxResolver

    answer = [{"host": "2001:db8::1"}, {"host": "192.0.2.1"}]
    calls = []

    async def resolve(self, host, port, family):
        calls.append(family)
        if cancel:
            raise asyncio.CancelledError
        return answer

    async def run():
        resolver = _WindowsOkxResolver()
        try:
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await resolver.resolve("www.okx.com", 443, socket.AF_UNSPEC)
            else:
                assert await resolver.resolve("www.okx.com", 443, socket.AF_UNSPEC) is answer
            assert calls == [socket.AF_UNSPEC]
        finally:
            await resolver.close()

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)
    asyncio.run(run())


def test_every_ccxt_client_opens_with_one_shared_verifying_context(context_builds):
    async def run() -> None:
        clients = [
            _generic("binance", "spot"),
            _generic("okx", "swap.linear"),
            _generic("binance", "spot", websocket=True),
            CandleScopeBinanceSpot({}),
            CandleScopeBinanceUSDM({}),
            CandleScopeOkx({}),
            CandleScopeOkxSpot({}),
        ]
        try:
            for exchange in clients:
                exchange.open()
            context = clients[0].ssl_context
            assert isinstance(context, ssl.SSLContext)
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname is True
            for exchange in clients:
                assert exchange.ssl_context is context
                assert exchange.tcp_connector._ssl is context
                if sys.platform == "win32":
                    assert isinstance(exchange.tcp_connector._resolver, aiohttp.ThreadedResolver)
        finally:
            for exchange in clients:
                await close_ccxt_exchange(exchange)

    asyncio.run(run())
    assert context_builds == [certifi.where()]


def test_shared_context_honours_ccxt_verify_cafile_and_explicit_context(
    context_builds,
    tmp_path,
):
    cafile = str(tmp_path / "ca.pem")
    shutil.copyfile(certifi.where(), cafile)
    explicit = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    async def run() -> None:
        unverified = _generic("binance", "spot")
        unverified.verify = False
        custom = CandleScopeOkx({"cafile": cafile})
        preset = _generic("okx", "spot")
        preset.ssl_context = explicit
        clients = [unverified, custom, preset]
        try:
            for exchange in clients:
                exchange.open()
            assert unverified.ssl_context is False
            assert unverified.tcp_connector._ssl is False
            assert custom.ssl_context is tls.shared_ssl_context(cafile)
            assert preset.ssl_context is explicit
        finally:
            for exchange in clients:
                await close_ccxt_exchange(exchange)

    asyncio.run(run())
    assert context_builds == [cafile]


def test_warmup_builds_the_default_context_off_thread(context_builds):
    tls.start_shared_ssl_context_warmup().join(timeout=30)

    assert context_builds == [certifi.where()]
    assert tls.shared_ssl_context(certifi.where()) is tls._contexts[(certifi.where(), False)]
    assert context_builds == [certifi.where()]
