"""Serveur GPU local (docker/gpu-worker) avec un moteur factice : validation, file unique, contrat avec rpg-media."""
import asyncio
import base64
from pathlib import Path
import sys
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from rpg_media.providers.images import ImageRequest, ProviderError
from rpg_media.providers.local_gpu import LocalImageProvider, LocalSpeechProvider
from rpg_media.providers.speech import SpeechRequest
from .test_local_gpu import png
from .test_piper_speech import wav

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker.app import create_app  # noqa: E402


class FakeBackend:
    def __init__(self, delay=0.0, fail=False):
        self.calls, self.delay, self.fail, self.active, self.overlap = [], delay, fail, 0, False
        self.guard = threading.Lock()

    def models(self):
        return {"design": "fake-design", "clone": "fake-clone", "image": "fake-image", "loaded": None}

    def work(self, *call):
        with self.guard:
            self.active += 1
            self.overlap |= self.active > 1
        time.sleep(self.delay)
        with self.guard:
            self.active -= 1
        if self.fail:
            raise RuntimeError("CUDA out of memory with SECRET_PROMPT")
        self.calls.append(call)

    def design(self, text, lang, description, seed):
        self.work("design", text, lang, description, seed)
        return wav()

    def clone(self, text, lang, reference, reference_text, seed):
        self.work("clone", text, lang, reference, reference_text, seed)
        return wav()

    def image(self, prompt, width, height, seed):
        self.work("image", prompt, width, height, seed)
        return png(width, height)


def test_worker_endpoints_and_validation():
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    assert client.get("/health").json()["status"] == "ok"
    response = client.post("/speech", json={"mode": "design", "text": "Bonjour.", "voice_design": "Voix grave.", "seed": 4})
    assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
    assert backend.calls[-1] == ("design", "Bonjour.", "fr", "Voix grave.", 4)
    reference = base64.b64encode(wav()).decode()
    assert client.post("/speech", json={"mode": "clone", "text": "Salut.", "reference_audio": reference,
                                        "reference_text": "Bonjour."}).status_code == 200
    assert backend.calls[-1][3] == wav()
    assert client.post("/image", json={"prompt": "dwarf", "width": 1024, "height": 1536, "seed": 1}).status_code == 200
    for path, body in (("/speech", {"mode": "design", "text": "x"}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": reference}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": "!!", "reference_text": "x"}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": base64.b64encode(b"MP3").decode(),
                                    "reference_text": "x"}),
                       ("/speech", {"mode": "design", "text": "x" * 1001, "voice_design": "v"}),
                       ("/image", {"prompt": "x", "width": 512, "height": 700})):
        assert client.post(path, json=body).status_code == 422, body


def test_worker_health_reports_card_memory_without_loading_a_model(monkeypatch):
    """Page santé (lot 1) : mémoire lue par torch.cuda.mem_get_info() si CUDA est là, `null` sinon (torch simulé)."""
    import types
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    cuda = types.SimpleNamespace(is_available=lambda: True, mem_get_info=lambda: (2 * 1024**3, 8 * 1024**3))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=cuda))
    body = client.get("/health").json()
    assert (body["busy"], body["memory_used_bytes"], body["memory_total_bytes"]) == (False, 6 * 1024**3, 8 * 1024**3)
    cuda.is_available = lambda: False
    assert {k: client.get("/health").json()[k] for k in ("memory_used_bytes", "memory_total_bytes")} == \
        {"memory_used_bytes": None, "memory_total_bytes": None}
    monkeypatch.setitem(sys.modules, "torch", None)  # torch absent : import impossible
    assert client.get("/health").json()["memory_total_bytes"] is None
    assert backend.calls == []


def test_worker_errors_are_opaque():
    client = TestClient(create_app(FakeBackend(fail=True)))
    response = client.post("/image", json={"prompt": "SECRET_PROMPT", "width": 1024, "height": 1024})
    assert response.status_code == 500 and "SECRET_PROMPT" not in response.text


def test_worker_runs_one_job_at_a_time():
    backend = FakeBackend(delay=0.05)
    app = create_app(backend)

    async def burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            bodies = [{"prompt": f"p{i}", "width": 1024, "height": 1024} for i in range(4)]
            return await asyncio.gather(*(client.post("/image", json=body) for body in bodies))

    responses = asyncio.run(burst())
    assert [r.status_code for r in responses] == [200] * 4 and len(backend.calls) == 4 and not backend.overlap


def test_rpg_media_providers_speak_the_worker_contract():
    backend = FakeBackend()
    transport = httpx.ASGITransport(app=create_app(backend))
    speech = LocalSpeechProvider(url="http://gpu:8090", transport=transport)
    image = LocalImageProvider(url="http://gpu:8090", transport=transport)
    assert asyncio.run(speech.available())
    asyncio.run(speech.generate(SpeechRequest(text="Bonjour.", lang="fr", format="wav", voice_design="Voix grave.", seed=9)))
    clone = SpeechRequest(text="Salut.", lang="fr", format="wav", reference_asset_id="asset/00000000-0000-0000-0000-000000000000", reference_text="Bonjour.")
    asyncio.run(speech.generate(clone, reference_audio=wav()))
    result = asyncio.run(image.generate(ImageRequest(type="portrait", prompt="dwarf", width=1024, height=1024, seed=3)))
    assert [call[0] for call in backend.calls] == ["design", "clone", "image"] and result.cost_amount == 0
    assert backend.calls[0] == ("design", "Bonjour.", "fr", "Voix grave.", 9)
    failing = LocalImageProvider(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(FakeBackend(fail=True))))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(failing.generate(ImageRequest(type="portrait", prompt="x", width=1024, height=1024)))


def test_cancelled_request_keeps_the_card_until_its_job_ends():
    backend = FakeBackend(delay=0.3)
    app = create_app(backend)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            body = {"prompt": "p", "width": 1024, "height": 1024}
            first = asyncio.create_task(client.post("/image", json=body))
            await asyncio.sleep(0.05)
            first.cancel()  # client gone: the GPU thread still runs
            return await client.post("/image", json=body)

    assert asyncio.run(scenario()).status_code == 200 and not backend.overlap
