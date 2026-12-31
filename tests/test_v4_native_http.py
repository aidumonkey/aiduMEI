"""Exercise native requests without opening a network connection."""
import httpx
import pytest

from ducky import engine_mode
from ducky.memory_kernel.impl_native import HttpEmbedder, NativeMemory
from ducky.security import egress


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AIDUMEI_ENGINE_MODE", "cloud")
    monkeypatch.delenv("AIDUMEI_NATIVE_EMBED_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("AIDUMEI_NATIVE_EMBED_RETRIES", raising=False)
    monkeypatch.setattr(egress, "guard_url", lambda *args: None)
    requests = []
    responses = []

    def post(self, url, **kwargs):
        requests.append((self.timeout.read, self.follow_redirects))
        status = responses.pop(0)
        if not status:
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(status, request=httpx.Request("POST", url),
                              json={"data": [{"embedding": [1.0]}]})

    monkeypatch.setattr(httpx.Client, "post", post)
    return requests, responses


@pytest.mark.parametrize("timeout,retries", [
    (None, None), ("nan", "-1"), ("inf", "3"), ("0", "bad"), ("31", "1.5"),
])
def test_default_and_invalid_settings(client, monkeypatch, timeout, retries):
    calls, responses = client
    if timeout:
        monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_TIMEOUT_SEC", timeout)
        monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_RETRIES", retries)
    responses.append(0)
    model = HttpEmbedder({})
    with pytest.raises(RuntimeError) as err:
        model.embed("synthetic")
    assert isinstance(err.value.__cause__, httpx.ReadTimeout)
    assert calls == [(5, False)]


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
def test_permanent_error_not_retried(client, monkeypatch, status):
    monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_RETRIES", "2")
    calls, responses = client
    responses.append(status)
    model = HttpEmbedder({})
    assert NativeMemory._try_embed(None, "q", "search", embedder=model) == (
        None, f"embedding_http_{status}")
    assert len(calls) == 1


def test_transient_recovery_and_exhaustion(client, monkeypatch):
    monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_TIMEOUT_SEC", "1.25")
    monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_RETRIES", "1")
    calls, responses = client
    responses.extend([503, 200, 0, 0])
    model = HttpEmbedder({})
    assert model.embed("q") == [1.0]
    assert NativeMemory._try_embed(None, "q", "search", embedder=model) == (
        None, "embedding_timeout")
    assert calls == [(1.25, False)] * 4


def test_egress_rechecked(client, monkeypatch):
    monkeypatch.setenv("AIDUMEI_NATIVE_EMBED_RETRIES", "2")
    calls, responses = client
    responses.append(502)
    allowed = iter([False, True, False])
    monkeypatch.setattr(engine_mode, "cloud_egress_allowed", lambda *_: next(allowed))
    model = HttpEmbedder({})
    for _ in range(2):
        with pytest.raises(RuntimeError, match="blocked_by_engine_mode"):
            model.embed("q")
    assert len(calls) == 1
