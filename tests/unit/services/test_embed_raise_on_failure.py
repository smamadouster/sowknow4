"""An embedding that cannot be computed is an error, never a made-up vector."""

import asyncio

import httpx
import numpy as np
import pytest

from app.services import embed_client, embedding_service, embedding_service_onnx
from app.utils.circuit_breaker import get_breaker

DIM = 1024
SECRET = "SECRET-TEXT"
BLANKS = ["", " ", "\n\t ", None]


@pytest.fixture(autouse=True)
def closed_breaker():
    get_breaker("embedding").__init__("embedding")
    yield
    get_breaker("embedding").__init__("embedding")


def fresh_service() -> embedding_service.EmbeddingService:
    """A new instance: the class is a singleton."""
    service = object.__new__(embedding_service.EmbeddingService)
    service.__init__()
    return service


class FakeModel:
    def __init__(self, error=None):
        self.error = error

    def encode(self, texts, **kwargs):
        if self.error:
            raise self.error
        return np.full((len(texts), DIM), 0.03125, dtype=np.float32)


@pytest.fixture
def unloadable(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("no model files")

    monkeypatch.setattr(embedding_service, "SentenceTransformer", refuse)
    return fresh_service()


@pytest.fixture
def loaded(monkeypatch):
    monkeypatch.setattr(
        embedding_service, "SentenceTransformer", lambda *a, **k: FakeModel()
    )
    return fresh_service()


# --- EmbeddingService ---------------------------------------------------------

CALLS = {
    "encode": lambda s: s.encode([SECRET]),
    "encode_single": lambda s: s.encode_single(SECRET),
    "encode_query": lambda s: s.encode_query(SECRET),
    "encode_async": lambda s: asyncio.run(s.encode_async([SECRET])),
}


@pytest.mark.parametrize("method", CALLS)
def test_service_raises_when_the_model_cannot_load(unloadable, method):
    for _ in range(2):  # the second call finds the load error already recorded
        with pytest.raises(RuntimeError) as caught:
            CALLS[method](unloadable)
        assert SECRET not in str(caught.value)


@pytest.mark.parametrize("method", CALLS)
def test_service_raises_when_the_library_is_missing(monkeypatch, method):
    """The backend container: sentence_transformers is not installed."""
    monkeypatch.setattr(embedding_service, "SentenceTransformer", None)
    with pytest.raises(RuntimeError):
        CALLS[method](fresh_service())


@pytest.mark.parametrize("method", CALLS)
def test_service_raises_when_the_model_fails(monkeypatch, method):
    broken = FakeModel(MemoryError("oom"))
    monkeypatch.setattr(
        embedding_service, "SentenceTransformer", lambda *a, **k: broken
    )
    with pytest.raises(MemoryError):
        CALLS[method](fresh_service())


@pytest.mark.parametrize("method", CALLS)
def test_service_works_when_loaded(loaded, method):
    result = CALLS[method](loaded)
    vector = result[0] if isinstance(result[0], list) else result
    assert len(vector) == DIM and any(vector)


@pytest.mark.parametrize("blank", BLANKS)
@pytest.mark.parametrize("method", ["encode_single", "encode_query"])
def test_service_refuses_blank_text(loaded, method, blank):
    with pytest.raises(ValueError):
        getattr(loaded, method)(blank)


def test_service_empty_list_needs_no_model(unloadable):
    assert unloadable.encode([]) == []
    assert asyncio.run(unloadable.encode_async([])) == []


# --- EmbeddingServiceONNX -----------------------------------------------------


@pytest.mark.parametrize(
    "call", [lambda s: s.encode([SECRET]), lambda s: s.encode_query(SECRET)]
)
@pytest.mark.parametrize("missing", ["session", "tokenizer"])
def test_onnx_raises_when_unavailable(monkeypatch, call, missing):
    def refuse(*args, **kwargs):
        raise OSError("no model files")

    module = embedding_service_onnx
    session = refuse if missing == "session" else lambda *a, **k: object()
    monkeypatch.setattr(module.ort, "InferenceSession", session)
    monkeypatch.setattr(module.AutoTokenizer, "from_pretrained", refuse)
    service = module.EmbeddingServiceONNX()
    for _ in range(2):
        with pytest.raises(OSError):
            call(service)
        assert not service.can_embed  # half loaded is not loaded
        assert service.health_check()["model_loaded"] is False


@pytest.mark.parametrize("blank", BLANKS)
def test_onnx_refuses_blank_query(blank):
    with pytest.raises(ValueError):
        embedding_service_onnx.EmbeddingServiceONNX().encode_query(blank)


def test_onnx_empty_list_needs_no_model():
    assert len(embedding_service_onnx.EmbeddingServiceONNX().encode([])) == 0


# --- EmbedClient ----------------------------------------------------------------


def client(handler) -> embed_client.EmbedClient:
    result = embed_client.EmbedClient()
    result._client = httpx.Client(transport=httpx.MockTransport(handler))
    return result


def raising(error):
    def handler(request):
        raise error("no answer")

    return handler


@pytest.mark.parametrize("method", CALLS)
@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(500, json={}),
        lambda request: httpx.Response(503, json={"detail": "not loaded"}),
        raising(httpx.ReadTimeout),
        raising(httpx.ConnectTimeout),
        raising(httpx.ConnectError),
    ],
    ids=["500", "503", "read-timeout", "connect-timeout", "refused"],
)
def test_client_raises_when_the_server_fails(monkeypatch, handler, method):
    monkeypatch.setattr(embed_client.time, "sleep", lambda seconds: None)
    service = client(handler)
    for _ in range(embed_client._CIRCUIT_FAILURE_THRESHOLD + 1):  # then circuit open
        with pytest.raises(RuntimeError) as caught:
            CALLS[method](service)
        assert SECRET not in str(caught.value)


@pytest.mark.parametrize("blank", BLANKS)
@pytest.mark.parametrize("method", ["encode_single", "encode_query"])
def test_client_refuses_blank_text_without_a_request(method, blank):
    def fail(request):
        raise AssertionError("no request expected")

    service = client(fail)
    with pytest.raises(ValueError):
        getattr(service, method)(blank)
    assert service._consecutive_failures == 0  # not the server's fault


def test_client_empty_list_makes_no_request():
    service = client(raising(AssertionError))
    assert service.encode([]) == []
    assert asyncio.run(service.encode_async([])) == []
