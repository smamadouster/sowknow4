"""
Embedding microservice with dynamic batching.

Coalesces concurrent requests of the same kind into larger encode calls to
improve CPU/BLAS utilization. Interactive queries (/embed-query) always go
before passages (/embed): see DynamicBatcher for the rules.

Endpoints
---------
POST /embed         — passage embeddings for indexing (list[str] → list[list[float]])
POST /embed-query   — query embedding for search    (str → list[float])
GET  /health        — liveness + model status + queue depth
"""

import faulthandler
import os
import signal
import sys
import traceback
from collections import deque
from collections.abc import Callable

faulthandler.enable()
faulthandler.register(signal.SIGUSR1, all_threads=True)

# ── CRITICAL: set thread counts BEFORE torch is imported ──
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

try:
    import torch

    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    print(
        f"[embed-server] torch threads set: intra={torch.get_num_threads()}, "
        f"interop={torch.get_num_interop_threads()}",
        flush=True,
    )
except Exception as e:
    print(f"[embed-server] torch thread config failed: {e}", flush=True)

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

# ── Backend switch ──────────────────────────────────────────────
# Set EMBED_BACKEND=onnx to use the ONNX/INT8 implementation.
# Default remains sentence-transformers for zero-downtime rollout.
if os.getenv("EMBED_BACKEND", "st") == "onnx":
    from app.services.embedding_service_onnx import embedding_service as svc
else:
    from app.services.embedding_service import EmbeddingService

    svc = EmbeddingService()

logger = logging.getLogger(__name__)

BATCH_WINDOW_MS = int(os.getenv("EMBED_BATCH_WINDOW_MS", "10"))
MAX_BATCH_SIZE = max(1, int(os.getenv("EMBED_MAX_BATCH_SIZE", "64")))  # texts per encode call
MAX_QUEUE_DEPTH = int(os.getenv("EMBED_MAX_QUEUE_DEPTH", "512"))  # waiting requests, per kind


@dataclass(eq=False)
class _Request:
    texts: list[str]
    future: asyncio.Future
    enqueued_at: float
    taken: int = 0  # texts already handed to an encode call
    vectors: list[list[float]] = field(default_factory=list)


class DynamicBatcher:
    """Background coroutine that runs one encode call at a time, queries first.

    - Before each call, waiting queries win over waiting passages, however many there
      are. So a query waits at most for the encode call already running.
    - An encode call has at most MAX_BATCH_SIZE texts. A bigger request is spread over
      several calls, and queries are served in between.
    - Starvation: a query call takes all waiting queries together (up to MAX_BATCH_SIZE),
      and a passage call runs whenever a call ends with no query waiting. Passages
      therefore progress unless new queries arrive during every single query call,
      without exception; no quota protects them from that, since queries come first.
    - Each kind has its own queue bound, so passages cannot get a query rejected.
    - Passages wait up to BATCH_WINDOW_MS for others to share their call; queries do
      not wait, they are coalesced while the previous call runs.
    """

    def __init__(self) -> None:
        self._queries: deque[_Request] = deque()
        self._passages: deque[_Request] = deque()
        self._arrival = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task | None = None

    def queue_depth(self) -> int:
        """Requests with texts still waiting for an encode call."""
        return len(self._queries) + len(self._passages)

    def start(self) -> None:
        self._stopping = False
        self._arrival = asyncio.Event()  # an Event belongs to the loop that first waits on it
        self._task = asyncio.create_task(self._run(), name="embed-batcher")

    async def stop(self) -> None:
        """Stop without waiting for a running encode call; waiting requests get a 503."""
        self._stopping = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._fail([*self._queries, *self._passages], self._shutdown_error)
        self._queries.clear()
        self._passages.clear()

    @staticmethod
    def _shutdown_error() -> Exception:
        return HTTPException(status_code=503, detail="embed server shutting down")

    @staticmethod
    def _fail(requests: list[_Request], error: Callable[[], Exception]) -> None:
        for request in requests:
            if not request.future.done():
                request.future.set_exception(error())

    async def submit(
        self, kind: Literal["passage", "query"], texts: list[str]
    ) -> list[list[float]]:
        if self._stopping:
            raise self._shutdown_error()
        if not texts:
            return []
        queue = self._queries if kind == "query" else self._passages
        if len(queue) >= MAX_QUEUE_DEPTH:
            raise HTTPException(status_code=503, detail="embed queue saturated")
        loop = asyncio.get_running_loop()
        request = _Request(texts, loop.create_future(), loop.time())
        queue.append(request)
        self._arrival.set()
        try:
            return await request.future
        finally:
            # Still queued only if cancelled, or failed before its last texts were taken
            if request in queue:
                queue.remove(request)

    async def _run(self) -> None:
        while not self._stopping:
            self._arrival.clear()
            if self._queries:
                await self._encode(self._queries, is_query=True)
            elif self._passages:
                delay = self._window_left()
                if delay <= 0:
                    await self._encode(self._passages, is_query=False)
                else:
                    await self._wait_arrival(delay)
            else:
                await self._wait_arrival(None)

    async def _wait_arrival(self, timeout: float | None) -> None:
        try:
            await asyncio.wait_for(self._arrival.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def _window_left(self) -> float:
        """Seconds the waiting passages may still wait for company."""
        if sum(len(r.texts) - r.taken for r in self._passages) >= MAX_BATCH_SIZE:
            return 0.0
        oldest = self._passages[0]
        if oldest.taken:
            return 0.0
        return oldest.enqueued_at + BATCH_WINDOW_MS / 1000 - asyncio.get_running_loop().time()

    @staticmethod
    def _take(queue: deque[_Request]) -> list[tuple[_Request, list[str]]]:
        """Take up to MAX_BATCH_SIZE texts, oldest request first."""
        parts: list[tuple[_Request, list[str]]] = []
        room = MAX_BATCH_SIZE
        while queue and room:
            request = queue[0]
            part = [] if request.future.done() else request.texts[request.taken : request.taken + room]
            request.taken += len(part)
            room -= len(part)
            if part:
                parts.append((request, part))
            if not part or request.taken == len(request.texts):
                queue.popleft()
        return parts

    async def _encode(self, queue: deque[_Request], *, is_query: bool) -> None:
        """Run one encode call for the texts at the head of *queue*."""
        parts = self._take(queue)
        if not parts:
            return
        requests = [request for request, _ in parts]
        flat = [text for _, part in parts for text in part]
        kind = "query" if is_query else "passage"

        def call() -> list[list[float]]:
            if is_query:
                # Inline the prefix here so we can batch many queries in one encode call
                vectors = svc.model.encode(
                    [f"query: {t}" for t in flat],
                    batch_size=len(flat),
                    normalize_embeddings=True,
                    show_progress_bar=False,
                )
            else:
                vectors = svc.encode(texts=flat, batch_size=len(flat))
            # Normalize to list of lists for JSON serialization regardless of backend
            if not isinstance(vectors, list):
                vectors = vectors.tolist()
            if len(vectors) != len(flat):
                raise RuntimeError(f"{len(vectors)} vectors for {len(flat)} texts")
            return vectors

        t0 = time.perf_counter()
        try:
            vectors = await asyncio.get_running_loop().run_in_executor(None, call)
        except asyncio.CancelledError:
            self._fail(requests, self._shutdown_error)
            raise
        except Exception as exc:
            # Neither log nor raise the message itself: it may quote the texts
            name = type(exc).__name__
            logger.error(
                "embed batch failed: items=%d texts=%d kind=%s error=%s\n%s",
                len(requests),
                len(flat),
                kind,
                name,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
            self._fail(requests, lambda: RuntimeError(f"encode call failed: {name}"))
            return

        dt_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            "embed batch ok: kind=%s items=%d texts=%d dt=%.1fms tput=%.1f/s",
            kind,
            len(requests),
            len(flat),
            dt_ms,
            len(flat) / max(dt_ms / 1000, 1e-6),
        )

        start = 0
        for request, part in parts:
            request.vectors.extend(vectors[start : start + len(part)])
            start += len(part)
            if len(request.vectors) == len(request.texts) and not request.future.done():
                request.future.set_result(request.vectors)


batcher = DynamicBatcher()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Embed server warming up — loading model...")
    await asyncio.to_thread(lambda: svc.model)  # trigger lazy load without blocking event loop
    batcher.start()
    logger.info(
        "Embed server ready (backend=%s, torch threads=%s).",
        os.getenv("EMBED_BACKEND", "st"),
        torch.get_num_threads() if "torch" in sys.modules else "n/a",
    )
    yield
    await batcher.stop()


app = FastAPI(title="SOWKNOW Embed Server", version="1.3.0", lifespan=lifespan)


class EmbedRequest(BaseModel):
    texts: list[str]
    batch_size: int = Field(default=32, ge=1, le=128)


class EmbedQueryRequest(BaseModel):
    text: str


@app.get("/health")
async def health() -> dict:
    return {**svc.health_check(), "queue_depth": batcher.queue_depth()}


@app.post("/embed")
async def embed(req: EmbedRequest) -> list[list[float]]:
    if not req.texts:
        return []
    if not svc.can_embed:
        raise HTTPException(status_code=503, detail="Embedding model not loaded")
    return await batcher.submit("passage", req.texts)


@app.post("/embed-query")
async def embed_query(req: EmbedQueryRequest) -> list[float]:
    if not req.text or not req.text.strip():
        return [0.0] * svc.embedding_dim
    if not svc.can_embed:
        raise HTTPException(status_code=503, detail="Embedding model not loaded")
    result = await batcher.submit("query", [req.text])
    return result[0]
