"""Scheduling in the embed server: interactive queries go before bulk passages."""

import asyncio
import logging
import threading
import time

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from embed_server import main

DIM = 4
SECRET = "SECRET-TEXT"


def vector(text):
    """Different for every "x<number>" text, so that misplaced vectors are noticed."""
    return [float(text.rsplit("x", 1)[-1])] * DIM


class FakeService:
    """Records encode calls as (kind, texts). ``gate`` closed: calls block."""

    can_embed = True
    embedding_dim = DIM

    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.started = threading.Semaphore(0)
        self.fail_on = None
        self.seconds = 0.0
        self.returns = None

    @property
    def model(self):
        return self

    def encode(self, texts, batch_size, normalize_embeddings=None, **kwargs):
        kind = "passage" if normalize_embeddings is None else "query"
        texts = [t.removeprefix("query: ") for t in texts]
        self.calls.append((kind, texts))
        self.started.release()
        assert self.gate.wait(10)
        time.sleep(self.seconds)
        if self.fail_on in texts:
            raise ValueError(f"cannot encode {texts}")
        if self.returns is not None:
            return self.returns
        return np.array([vector(t) for t in texts])

    def health_check(self):
        return {"status": "healthy", "model_loaded": True}

    async def wait_started(self):
        assert await asyncio.to_thread(self.started.acquire, timeout=10)


@pytest.fixture
def svc(monkeypatch):
    service = FakeService()
    monkeypatch.setattr(main, "svc", service)
    monkeypatch.setattr(main, "MAX_BATCH_SIZE", 4)
    monkeypatch.setattr(main, "MAX_QUEUE_DEPTH", 8)
    monkeypatch.setattr(main, "BATCH_WINDOW_MS", 5)
    yield service
    service.gate.set()


@pytest.fixture
async def batcher(svc):
    result = main.DynamicBatcher()
    result.start()
    yield result
    svc.gate.set()
    await asyncio.wait_for(result.stop(), 10)


def texts(start, count):
    return [f"x{n}" for n in range(start, start + count)]


def submit(batcher, kind, items):
    return asyncio.ensure_future(batcher.submit(kind, items))


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


async def finish(*tasks):
    return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)


async def test_waiting_query_goes_before_every_waiting_passage(svc, batcher):
    svc.gate.clear()
    passages = [submit(batcher, "passage", texts(0, 4))]
    await svc.wait_started()
    passages += [submit(batcher, "passage", texts(10 * n, 4)) for n in range(1, 8)]
    await settle()
    queries = [submit(batcher, "query", [f"x{n}"]) for n in (900, 901)]
    await settle()
    svc.gate.set()
    results = await finish(*passages, *queries)
    assert [kind for kind, _ in svc.calls] == ["passage", "query"] + ["passage"] * 7
    assert svc.calls[1][1] == ["x900", "x901"]
    assert results[-2:] == [[vector("x900")], [vector("x901")]]


async def test_query_is_served_between_the_calls_of_one_big_request(svc, batcher):
    svc.gate.clear()
    big = submit(batcher, "passage", texts(0, 18))
    await svc.wait_started()
    query = submit(batcher, "query", ["x900"])
    await settle()
    svc.gate.set()
    vectors, answer = await finish(big, query)
    assert [(kind, len(t)) for kind, t in svc.calls] == [
        ("passage", 4),
        ("query", 1),
        ("passage", 4),
        ("passage", 4),
        ("passage", 4),
        ("passage", 2),
    ]
    assert vectors == [vector(t) for t in texts(0, 18)]
    assert answer == [vector("x900")]


async def test_every_request_gets_its_own_vectors_in_order(svc, batcher):
    sizes = [1, 7, 3, 4, 9, 2, 5]
    requests = [texts(100 * n, size) for n, size in enumerate(sizes)]
    results = await finish(*[submit(batcher, "passage", r) for r in requests])
    assert results == [[vector(t) for t in r] for r in requests]
    assert max(len(t) for _, t in svc.calls) <= 4
    assert len(svc.calls) == 8  # 31 texts: requests share calls


async def test_query_does_not_wait_for_the_passage_batching_window(
    svc, batcher, monkeypatch
):
    monkeypatch.setattr(main, "BATCH_WINDOW_MS", 60_000)
    passage = submit(batcher, "passage", ["x1"])
    await settle()
    query = submit(batcher, "query", ["x2"])
    assert await asyncio.wait_for(query, 5) == [vector("x2")]
    assert svc.calls == [("query", ["x2"])]
    full = submit(batcher, "passage", texts(10, 3))  # a full batch does not wait either
    await finish(passage, full)
    assert svc.calls[1:] == [("passage", ["x1", "x10", "x11", "x12"])]


async def test_passage_backlog_does_not_reject_queries_and_both_are_bounded(
    svc, batcher
):
    svc.gate.clear()
    running = submit(batcher, "passage", texts(0, 4))
    await svc.wait_started()
    waiting = [submit(batcher, "passage", ["x1"]) for _ in range(8)]
    await settle()
    with pytest.raises(HTTPException) as caught:
        await batcher.submit("passage", ["x1"])
    assert (caught.value.status_code, caught.value.detail) == (
        503,
        "embed queue saturated",
    )
    queries = [submit(batcher, "query", ["x2"]) for _ in range(8)]
    await settle()
    with pytest.raises(HTTPException) as caught:
        await batcher.submit("query", ["x2"])
    assert caught.value.status_code == 503
    assert batcher.queue_depth() == 16
    svc.gate.set()
    results = await finish(running, *waiting, *queries)
    assert not [r for r in results if isinstance(r, Exception)]
    assert batcher.queue_depth() == 0


async def test_passages_progress_under_steady_queries(svc, batcher):
    """Queries keep the server busy about half of the time."""
    svc.seconds = 0.005
    stop = asyncio.Event()
    served = []

    async def user():
        while not stop.is_set():
            served.append(await batcher.submit("query", ["x1"]))
            await asyncio.sleep(0.01)

    user_task = asyncio.ensure_future(user())
    await finish(*[submit(batcher, "passage", texts(0, 20)) for _ in range(4)])
    stop.set()
    await finish(user_task)
    assert len(served) >= 5


async def test_failure_hits_only_the_requests_of_that_call(svc, batcher, caplog):
    svc.gate.clear()
    svc.fail_on = "x13"
    first = submit(batcher, "passage", texts(0, 4))
    await svc.wait_started()
    failing = submit(
        batcher, "passage", texts(10, 9)
    )  # x13 is in this one's first call
    later = submit(batcher, "passage", texts(30, 4))
    query = submit(batcher, "query", ["x900"])
    await settle()
    svc.gate.set()
    results = await finish(first, failing, later, query)
    assert isinstance(results[1], RuntimeError)
    assert "x13" not in str(results[1]) and "x13" not in caplog.text
    assert results[0] == [vector(t) for t in texts(0, 4)]
    assert results[2] == [vector(t) for t in texts(30, 4)]
    assert results[3] == [vector("x900")]
    assert len(svc.calls) == 4  # the rest of the failed request is not computed


@pytest.mark.parametrize("returned", [[], [[1.0] * DIM] * 3, None.__class__, 5])
async def test_a_malformed_result_fails_the_call_not_the_batcher(
    svc, batcher, returned
):
    svc.returns = returned
    assert isinstance((await finish(submit(batcher, "query", ["x1"])))[0], RuntimeError)
    svc.returns = None
    assert await finish(submit(batcher, "query", ["x1"])) == [[vector("x1")]]


async def test_cancelled_requests_are_dropped(svc, batcher):
    svc.gate.clear()
    running = submit(batcher, "passage", texts(0, 6))
    await svc.wait_started()
    waiting = submit(batcher, "passage", texts(10, 3))
    cancelled_query = submit(batcher, "query", ["x900"])
    kept = submit(batcher, "passage", texts(20, 3))
    await settle()
    for task in (running, waiting, cancelled_query):
        task.cancel()
    await settle()
    assert batcher.queue_depth() == 1
    svc.gate.set()
    assert await finish(kept) == [[vector(t) for t in texts(20, 3)]]
    assert svc.calls[1:] == [("passage", texts(20, 3))]


async def test_stop_fails_pending_requests_at_once(svc):
    batcher = main.DynamicBatcher()
    batcher.start()
    svc.gate.clear()
    tasks = [submit(batcher, "passage", texts(0, 6))]
    await svc.wait_started()
    tasks += [
        submit(batcher, "passage", ["x1"]),
        submit(batcher, "query", ["x2"]),
    ]
    await settle()
    await asyncio.wait_for(batcher.stop(), 2)  # although the encode call still runs
    results = await finish(*tasks)
    assert [r.status_code for r in results] == [503] * 3
    with pytest.raises(HTTPException):
        await batcher.submit("query", ["x3"])
    svc.gate.set()


async def test_empty_request_does_not_wait(svc, batcher):
    assert await asyncio.wait_for(batcher.submit("passage", []), 5) == []
    assert svc.calls == []


async def test_stop_when_idle_or_never_started(svc):
    await asyncio.wait_for(main.DynamicBatcher().stop(), 2)
    batcher = main.DynamicBatcher()
    batcher.start()
    await settle()
    await asyncio.wait_for(batcher.stop(), 2)


def test_http_api_is_unchanged(svc, monkeypatch, caplog):
    monkeypatch.setattr(main, "batcher", main.DynamicBatcher())
    caplog.set_level(logging.DEBUG)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        body = {"texts": [f"{SECRET}x{n}" for n in range(10)], "batch_size": 8}
        response = client.post("/embed", json=body)
        assert response.status_code == 200
        assert response.json() == [vector(f"x{n}") for n in range(10)]
        assert client.post("/embed", json={"texts": []}).json() == []
        query = client.post("/embed-query", json={"text": f"{SECRET}x7"})
        assert query.json() == vector("x7")
        health = client.get("/health").json()
        assert (
            health.items()
            >= {
                "status": "healthy",
                "model_loaded": True,
                "queue_depth": 0,
            }.items()
        )
        svc.fail_on = f"{SECRET}x7"
        failed = client.post("/embed-query", json={"text": f"{SECRET}x7"})
        assert failed.status_code == 500 and SECRET not in failed.text
        svc.can_embed = False
        assert client.post("/embed", json={"texts": ["x1"]}).status_code == 503
        assert client.post("/embed-query", json={"text": "x1"}).status_code == 503
    assert SECRET not in caplog.text


def test_batcher_can_be_restarted_in_another_event_loop(svc, monkeypatch):
    monkeypatch.setattr(main, "batcher", main.DynamicBatcher())
    for _ in range(2):
        with TestClient(main.app) as client:
            assert client.post("/embed-query", json={"text": "x7"}).json() == vector(
                "x7"
            )
