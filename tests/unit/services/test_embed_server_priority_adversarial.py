"""Adversarial checks of the embed server's scheduler: random load, cancellation, failures."""

import asyncio
import random
import threading
import time

import numpy as np
import pytest
from fastapi import HTTPException

from embed_server import main


class Service:
    """Encodes "<n>" as [n]. Fails calls containing a negative number."""

    can_embed = True
    embedding_dim = 1

    def __init__(self, seconds=lambda: 0.0):
        self.seconds, self.calls = seconds, []
        self.running = self.most_running = 0
        self.lock = threading.Lock()

    @property
    def model(self):
        return self

    def encode(self, texts, batch_size, normalize_embeddings=None, **kwargs):
        kind = "passage" if normalize_embeddings is None else "query"
        numbers = [int(t.removeprefix("query: ")) for t in texts]
        with self.lock:
            self.calls.append((kind, numbers, time.monotonic()))
            self.running += 1
            self.most_running = max(self.most_running, self.running)
        time.sleep(self.seconds())
        with self.lock:
            self.running -= 1
        if min(numbers) < 0:
            raise ValueError(f"private {texts}")
        return np.array([[float(n)] for n in numbers])


@pytest.fixture
def start(monkeypatch):
    monkeypatch.setattr(main, "MAX_BATCH_SIZE", 4)
    monkeypatch.setattr(main, "MAX_QUEUE_DEPTH", 1000)
    monkeypatch.setattr(main, "BATCH_WINDOW_MS", 1)

    def run(service):
        monkeypatch.setattr(main, "svc", service)
        batcher = main.DynamicBatcher()
        batcher.start()
        return batcher

    return run


@pytest.mark.parametrize("seed", range(12))
async def test_random_load_with_failures_and_cancellations(start, seed):
    """Every request ends; the answer is its own vectors, or the failure of a call it was in."""
    rng = random.Random(seed)
    service = Service(lambda: rng.choice([0, 0, 0.001, 0.003]))
    batcher = start(service)
    tasks, serial = [], 1
    for _ in range(150):
        kind = rng.choice(["passage", "passage", "query"])
        size = 1 if kind == "query" else rng.randint(1, 13)
        numbers = list(range(serial, serial + size))
        serial += size
        if rng.random() < 0.06:
            numbers[rng.randrange(size)] *= -1
        task = asyncio.ensure_future(batcher.submit(kind, [str(n) for n in numbers]))
        tasks.append((task, numbers))
        if rng.random() < 0.2:
            rng.choice(tasks)[0].cancel()
        await asyncio.sleep(rng.choice([0, 0, 0, 0.001, 0.004]))
    results = await asyncio.wait_for(
        asyncio.gather(*[t for t, _ in tasks], return_exceptions=True), 20
    )
    failed_calls = [set(numbers) for _, numbers, _ in service.calls if min(numbers) < 0]
    for (_, numbers), result in zip(tasks, results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            continue
        if isinstance(result, Exception):
            assert any(call & set(numbers) for call in failed_calls), result
            assert "private" not in str(result)
        else:
            assert result == [[float(n)] for n in numbers]
    assert max(len(numbers) for _, numbers, _ in service.calls) <= 4
    assert service.most_running == 1
    assert batcher.queue_depth() == 0
    assert await asyncio.wait_for(batcher.submit("query", ["5"]), 5) == [[5.0]]
    await asyncio.wait_for(batcher.stop(), 5)


async def test_no_passage_call_starts_while_a_query_waits(start):
    """The ordering rule under a permanent passage backlog."""
    service = Service(lambda: 0.002)
    batcher = start(service)
    backlog = [
        asyncio.ensure_future(batcher.submit("passage", ["1"] * 9)) for _ in range(60)
    ]
    for n in range(40):
        await asyncio.sleep(0.003)
        already_started = len(service.calls)
        await asyncio.wait_for(batcher.submit("query", [str(1000 + n)]), 5)
        since = [kind for kind, _, _ in service.calls[already_started:]]
        # At most one call can slip in: the one being handed to the thread pool.
        assert since[: since.index("query")] in ([], ["passage"])
    await asyncio.wait_for(asyncio.gather(*backlog), 20)
    await batcher.stop()


async def test_queries_are_bounded_per_call_and_keep_their_order(start):
    service = Service(lambda: 0.002)
    batcher = start(service)
    answers = await asyncio.wait_for(
        asyncio.gather(*[batcher.submit("query", [str(n)]) for n in range(1, 31)]), 10
    )
    assert answers == [[[float(n)]] for n in range(1, 31)]
    assert max(len(numbers) for _, numbers, _ in service.calls) <= 4
    await batcher.stop()


async def test_cancelling_one_request_keeps_its_companions_in_the_running_call(start):
    release = threading.Event()
    service = Service()
    service.seconds = lambda: 0 if release.wait(10) else 0
    batcher = start(service)
    a, b = (
        asyncio.ensure_future(batcher.submit("passage", items))
        for items in (["1", "2"], ["3", "4", "5", "6"])
    )
    while not service.calls:
        await asyncio.sleep(0.001)
    assert service.calls[0][1] == [1, 2, 3, 4]
    a.cancel()
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.wait_for(b, 5) == [[3.0], [4.0], [5.0], [6.0]]
    await batcher.stop()


async def test_idle_then_busy_then_idle(start):
    service = Service()
    batcher = start(service)
    for n in range(1, 6):
        await asyncio.sleep(0.02)  # well past the batching window
        assert await asyncio.wait_for(batcher.submit("passage", [str(n)]), 5) == [[n]]
        assert await asyncio.wait_for(batcher.submit("query", [str(n)]), 5) == [[n]]
    calls = len(service.calls)
    await asyncio.sleep(0.05)
    assert len(service.calls) == calls == 10
    await batcher.stop()


@pytest.mark.parametrize("delay", [0, 0.001, 0.002, 0.004, 0.007])
async def test_stop_at_any_moment_answers_everybody(start, delay):
    service = Service(lambda: 0.002)
    batcher = start(service)
    tasks = [
        asyncio.ensure_future(batcher.submit(kind, items))
        for kind, items in [("passage", ["1"] * 11), ("query", ["2"])] * 5
    ]
    await asyncio.sleep(delay)
    await asyncio.wait_for(batcher.stop(), 2)
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
    for result in results:
        assert isinstance(result, list) or (
            isinstance(result, HTTPException) and result.status_code == 503
        )
