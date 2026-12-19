"""A reused native preparation named as a FOLLOW rebuild answers with the job, not a 500 (#951)."""
import threading

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import data_preparation
from app.backtest.errors import BacktestError
from tests.test_data_preparation import async_test

BASE = "native_" + "b" * 32
RUN = "native_" + "a" * 32
BODY = dict(idempotency_key="follow-link-001", language="pine", parameters={},
    source='//@version=6\nstrategy("S")\n',
    context=dict(exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1h",
        range_mode="CUSTOM", fidelity_preference="FAST", start_time_ms=0, end_time_ms=3_600_000 * 24 - 1))


class Native:
    def __init__(self, error=None):
        self.error, self.links, self.threads = error, [], []

    def link_follow(self, run_id, base_run_id):
        self.threads.append(threading.current_thread())
        if self.error:
            raise self.error
        self.links.append((run_id, base_run_id))


class Service:
    """The route's two collaborators: the stored job and the storage executor."""
    def __init__(self, job):
        self.job = job
        self.repository = type("Repository", (), {"by_idempotency": lambda _self, key: job})()

    async def storage(self, function, *args, **kwargs):
        import asyncio
        return await asyncio.to_thread(function, *args, **kwargs)


def job(*, launched):
    result = {"native_run": {"run_id": RUN}} if launched else None
    return {"id": "job-1", "state": "READY" if launched else "RUNNING", "result": result,
            "request": {"intent": {"submission": {}}}}


async def post(monkeypatch, stored, native, headers):
    monkeypatch.setattr(data_preparation, "preparation_identity", lambda *args, **kwargs: {})
    app = FastAPI()
    app.state.data_preparation_service = Service(stored)
    app.state.backtest_runtime = type("Runtime", (), {"native": native})()
    app.include_router(data_preparation.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/data-preparations/native-strategy", json=BODY, headers=headers)


@async_test
async def test_reused_preparation_links_its_run_to_the_followed_run(monkeypatch):
    native = Native()
    response = await post(monkeypatch, job(launched=True), native, {"Strategy-Follow-Of": BASE})
    assert response.status_code == 202, response.text
    assert response.json()["id"] == "job-1"
    assert native.links == [(RUN, BASE)]
    # The link takes the native store's lock and writes: never on the event loop.
    assert native.threads and native.threads[0] is not threading.main_thread()


@async_test
async def test_reused_preparation_that_has_not_launched_returns_the_job(monkeypatch):
    native = Native()
    response = await post(monkeypatch, job(launched=False), native, {"Strategy-Follow-Of": BASE})
    assert response.status_code == 202, response.text
    assert response.json()["id"] == "job-1"
    assert native.links == []


@async_test
async def test_reused_preparation_with_an_invalid_base_is_refused(monkeypatch):
    native = Native(BacktestError("FOLLOW_BASE_INVALID", "a FOLLOW rebuild follows one of the user's own runs"))
    response = await post(monkeypatch, job(launched=True), native, {"Strategy-Follow-Of": BASE})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "FOLLOW_BASE_INVALID"


@async_test
async def test_reused_preparation_without_the_header_links_nothing(monkeypatch):
    native = Native()
    response = await post(monkeypatch, job(launched=True), native, {})
    assert response.status_code == 202, response.text
    assert native.links == []
