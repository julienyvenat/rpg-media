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
from rpg_media.providers.local_gpu import LocalCutout, LocalImageProvider, LocalSpeechProvider, LocalWallDetector
from rpg_media.providers.speech import SpeechRequest
from .test_local_gpu import png
from .test_piper_speech import wav

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker.app import create_app  # noqa: E402
from gpu_worker.backend import TILE, GpuBackend, tiles  # noqa: E402


class FakeBackend:
    def __init__(self, delay=0.0, fail=False):
        self.calls, self.delay, self.fail, self.active, self.overlap = [], delay, fail, 0, False
        self.guard = threading.Lock()

    def models(self):
        return {"design": "fake-design", "clone": "fake-clone", "image": "fake-image", "walls": "fake-walls",
                "cutout": "fake-cutout", "loaded": None}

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

    def walls(self, picture):
        self.work("walls", picture)
        return [[1.0, 2.0, 30.0, 2.0]]

    def cutout(self, picture):
        self.work("cutout", picture)
        return cutout_png(picture)


def cutout_png(picture):
    """Détourage factice : même taille, bord transparent, centre opaque."""
    from PIL import Image
    import io
    with Image.open(io.BytesIO(picture)) as source:
        result = source.convert("RGBA")
    alpha = Image.new("L", result.size, 0)
    alpha.paste(255, (result.width // 4, result.height // 4, 3 * result.width // 4, 3 * result.height // 4))
    result.putalpha(alpha)
    output = io.BytesIO()
    result.save(output, format="PNG")
    return output.getvalue()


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


def test_worker_walls_route_returns_raw_segments():
    """CDC Murs, lot 2 : POST /walls lit une carte PNG et rend des segments en pixels ; rien d'autre n'est accepté."""
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    map_png = png(64, 48)
    response = client.post("/walls", json={"image": base64.b64encode(map_png).decode()})
    assert response.status_code == 200 and response.json() == {"lines": [[1.0, 2.0, 30.0, 2.0]]}
    assert backend.calls[-1] == ("walls", map_png)
    for body in ({"image": "!!"}, {"image": base64.b64encode(b"GIF89a....").decode()}, {"image": "aGVsbG8=", "x": 1}, {}):
        assert client.post("/walls", json=body).status_code == 422, body
    assert len(backend.calls) == 1
    failing = TestClient(create_app(FakeBackend(fail=True)))
    error = failing.post("/walls", json={"image": base64.b64encode(map_png).decode()})
    assert error.status_code == 500 and "SECRET" not in error.text


def test_wall_detector_speaks_the_worker_contract():
    backend = FakeBackend()
    detector = LocalWallDetector(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(backend)))
    assert asyncio.run(detector.state()) == "ready"
    assert asyncio.run(detector.lines(png(64, 48))) == [[1.0, 2.0, 30.0, 2.0]]
    failing = LocalWallDetector(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(FakeBackend(fail=True))))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(failing.lines(png(64, 48)))


@pytest.mark.parametrize("width, height", [(100, 80), (512, 512), (1500, 1000), (2048, 1529)])
def test_tiles_cover_the_whole_map_with_overlap(width, height):
    corners = tiles(width, height)
    assert len(set(corners)) == len(corners)
    for x in range(0, width, 7):
        for y in range(0, height, 7):
            assert any(cx <= x < cx + TILE and cy <= y < cy + TILE for cx, cy in corners), (x, y)
    assert all(cx >= 0 and cy >= 0 and (cx + TILE <= width or cx == 0) and (cy + TILE <= height or cy == 0)
               for cx, cy in corners)


def test_backend_reads_every_tile_and_shifts_its_segments(monkeypatch):
    """GpuBackend.walls sans GPU : torch, numpy et M-LSD simulés ; chaque segment est ramené aux pixels de la carte."""
    import contextlib
    import types

    class Pixels:
        def __init__(self, width, height, x=0, y=0):
            self.shape, self.origin = (height, width, 3), (x, y)

        def __getitem__(self, key):
            rows, columns = key
            return Pixels(min(columns.stop, self.shape[1]) - columns.start, min(rows.stop, self.shape[0]) - rows.start,
                          columns.start, rows.start)

    seen = []

    def pred_lines(tile, model, shape, score, distance):
        seen.append(tile.origin)
        if tile.origin == (0, 0):
            raise IndexError  # tuile sans segment
        return [[1.0, 2.0, 3.0, 4.0]]

    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(
        array=lambda picture: Pixels(*picture.size), ascontiguousarray=lambda value: value))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(no_grad=contextlib.nullcontext))
    monkeypatch.setitem(sys.modules, "controlnet_aux", types.ModuleType("controlnet_aux"))
    monkeypatch.setitem(sys.modules, "controlnet_aux.mlsd", types.ModuleType("controlnet_aux.mlsd"))
    monkeypatch.setitem(sys.modules, "controlnet_aux.mlsd.utils", types.SimpleNamespace(pred_lines=pred_lines))
    backend = GpuBackend()
    backend.load_walls = lambda: "m-lsd"
    lines = backend.walls(png(1000, 600))
    assert seen == tiles(1000, 600) == [(0, 0), (448, 0), (488, 0), (0, 88), (448, 88), (488, 88)]
    assert lines == [[1.0 + x, 2.0 + y, 3.0 + x, 4.0 + y] for x, y in seen if (x, y) != (0, 0)]


def test_worker_cutout_route_returns_a_transparent_png():
    """ID-12 : POST /cutout rend le portrait sans fond (PNG avec transparence) ; rien d'autre n'est accepté."""
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    portrait = png(64, 96)
    response = client.post("/cutout", json={"image": base64.b64encode(portrait).decode()})
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG") and backend.calls[-1] == ("cutout", portrait)
    for body in ({"image": "!!"}, {"image": base64.b64encode(b"GIF89a....").decode()}, {"image": "aGVsbG8=", "x": 1}, {}):
        assert client.post("/cutout", json=body).status_code == 422, body
    error = TestClient(create_app(FakeBackend(fail=True))).post("/cutout", json={"image": base64.b64encode(portrait).decode()})
    assert error.status_code == 500 and "SECRET" not in error.text


def test_cutout_does_not_wait_for_the_card():
    """Le détourage tourne sur le processeur : il passe pendant qu'une image occupe la carte."""
    class Busy(FakeBackend):
        def cutout(self, picture):
            return cutout_png(picture)

    backend = Busy(delay=0.5)
    app = create_app(backend)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            image = asyncio.create_task(client.post("/image", json={"prompt": "p", "width": 1024, "height": 1024}))
            await asyncio.sleep(0.05)
            health = (await client.get("/health")).json()
            cut = await client.post("/cutout", json={"image": base64.b64encode(png(8, 8)).decode()})
            done_first = not image.done()
            await image
            return health, cut, done_first

    health, cut, done_first = asyncio.run(scenario())
    assert health["busy"] and cut.status_code == 200 and done_first


def test_local_cutout_speaks_the_worker_contract():
    from PIL import Image
    import io
    backend = FakeBackend()
    cutout = LocalCutout(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(backend)))
    assert asyncio.run(cutout.state()) == "ready"
    result = asyncio.run(cutout.cutout(png(64, 96)))
    with Image.open(io.BytesIO(result)) as picture:
        assert picture.mode == "RGBA" and picture.size == (64, 96) and picture.getpixel((0, 0))[3] == 0
    failing = LocalCutout(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(FakeBackend(fail=True))))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(failing.cutout(png(8, 8)))


def test_local_cutout_reports_an_outdated_worker():
    class Old(FakeBackend):
        def models(self):
            return {"design": "d", "clone": "c", "image": "i", "walls": "w", "loaded": None}
    old = LocalCutout(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(Old())))
    assert asyncio.run(old.state()) == "outdated"


def test_backend_cutout_keeps_size_and_returns_png(monkeypatch):
    """GpuBackend.cutout sans rembg : la session est créée une fois, sur le processeur, et l'image sort en PNG RGBA."""
    from PIL import Image
    import io
    created = []

    class Rembg:
        @staticmethod
        def new_session(name, providers):
            created.append((name, providers))
            return "session"

        @staticmethod
        def remove(image, session):
            assert session == "session" and image.mode == "RGB"
            return image.convert("RGBA")

    monkeypatch.setitem(sys.modules, "rembg", Rembg)
    backend = GpuBackend()
    for _ in range(2):
        with Image.open(io.BytesIO(backend.cutout(png(40, 60)))) as picture:
            assert picture.format == "PNG" and picture.mode == "RGBA" and picture.size == (40, 60)
    assert created == [("isnet-general-use", ["CPUExecutionProvider"])]
