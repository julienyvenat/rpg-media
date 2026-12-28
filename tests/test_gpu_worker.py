"""Serveur GPU local (docker/gpu-worker) avec un moteur factice : validation, file unique, contrat avec rpg-media."""
import asyncio
import base64
import json
from pathlib import Path
import sys
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from rpg_media.providers.images import ImageRequest, ProviderError
from rpg_media.providers.animation import fake_webm
from rpg_media.providers.local_gpu import LocalAnimationProvider, LocalCutout, LocalImageProvider, LocalMusicProvider, LocalSpeechProvider, LocalWallDetector
from rpg_media.providers.music import MusicRequest
from rpg_media.providers.speech import SpeechRequest
from .test_local_gpu import png
from .test_piper_speech import wav

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker.app import LoopNotFound, create_app  # noqa: E402
from gpu_worker.backend import TILE, GpuBackend, tiles  # noqa: E402


class FakeBackend:
    def __init__(self, delay=0.0, fail=False):
        self.calls, self.delay, self.fail, self.active, self.overlap = [], delay, fail, 0, False
        self.guard = threading.Lock()

    def models(self):
        return {"design": "fake-design", "clone": "fake-clone", "image": "fake-image", "walls": "fake-walls",
                "cutout": "fake-cutout", "music": "fake-music", "animation": "fake-animation", "loaded": None}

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

    def clone(self, text, lang, reference, reference_text, seed, emotion=None):
        self.work("clone", text, lang, reference, reference_text, seed, emotion)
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

    def animate(self, picture, seconds):
        self.work("animate", picture, seconds)
        return fake_webm()

    def music(self, prompt, bpm, seed, lyrics=None, vocal_language=None):
        if lyrics is not None:
            self.work("music", prompt, bpm, seed, lyrics, vocal_language)
            return wav(), {"seed": seed, "song": True, "duration_s": 118.0, "start_s": 0.25}
        self.work("music", prompt, bpm, seed)
        if prompt.startswith("no loop"):
            raise LoopNotFound()
        return wav(), {"seed": seed + 1, "duration_s": 150.25, "start_s": 0.5, "cut_s": 150.75, "jump_db": 1.5,
                       "similarity": 0.91, "end_silence_s": 0.0}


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
    assert backend.calls[-1][3] == wav() and backend.calls[-1][6] is None
    assert client.post("/speech", json={"mode": "clone", "text": "Dehors !", "reference_audio": reference,
                                        "reference_text": "Bonjour.", "emotion": "anger"}).status_code == 200
    assert backend.calls[-1][6] == "anger"
    assert client.post("/image", json={"prompt": "dwarf", "width": 1024, "height": 1536, "seed": 1}).status_code == 200
    for path, body in (("/speech", {"mode": "design", "text": "x"}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": reference}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": "!!", "reference_text": "x"}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": base64.b64encode(b"MP3").decode(),
                                    "reference_text": "x"}),
                       ("/speech", {"mode": "design", "text": "x" * 1001, "voice_design": "v"}),
                       ("/speech", {"mode": "design", "text": "x", "voice_design": "v", "emotion": "fear"}),
                       ("/speech", {"mode": "clone", "text": "x", "reference_audio": reference, "reference_text": "x",
                                    "emotion": "(scared)"}),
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
    clone = SpeechRequest(text="Salut.", lang="fr", format="wav", reference_asset_id="asset/00000000-0000-0000-0000-000000000000", reference_text="Bonjour.", emotion="threat")
    asyncio.run(speech.generate(clone, reference_audio=wav()))
    assert backend.calls[1][6] == "threat"
    result = asyncio.run(image.generate(ImageRequest(type="portrait", prompt="dwarf", width=1024, height=1024, seed=3)))
    assert [call[0] for call in backend.calls] == ["design", "clone", "image"] and result.cost_amount == 0
    assert backend.calls[0] == ("design", "Bonjour.", "fr", "Voix grave.", 9)
    failing = LocalImageProvider(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(FakeBackend(fail=True))))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(failing.generate(ImageRequest(type="portrait", prompt="x", width=1024, height=1024)))


def fish_modules(monkeypatch, events, init_fails=False, codec_fails=False):
    """Fish Speech et torch simulés : chargement, requêtes reçues par le moteur, arrêt du fil du modèle de langue."""
    import queue as queues
    import types

    class Engine:
        def __init__(self, llama_queue, decoder_model, precision, compile):
            events.append(("engine", decoder_model, precision, compile))

        def inference(self, request):
            events.append(("speak", request.text, request.seed, request.references[0].audio,
                           request.references[0].text))
            yield types.SimpleNamespace(code="final", audio=(44100, [0.0] * 441), error=None)

    def launch(checkpoint_path, device, precision, compile):
        events.append(("llama", checkpoint_path, device, precision, compile))
        requests, ready = queues.Queue(), threading.Event()

        def worker():  # même nom de fonction que dans Fish Speech : le moteur reconnaît son fil ainsi
            if init_fails:
                raise MemoryError("CUDA out of memory")  # comme Fish Speech : l'attente du chargement ne finit jamais
            ready.set()
            while requests.get() is not None:
                pass
            events.append(("llama-stopped",))
        threading.Thread(target=worker, daemon=True).start()
        ready.wait()
        return requests

    def codec(config_name, checkpoint_path, device):
        events.append(("codec", config_name, checkpoint_path))
        if codec_fails:
            raise RuntimeError("codec")
        return "codec"

    def module(**names):
        return types.SimpleNamespace(**names)

    monkeypatch.setitem(sys.modules, "torch", module(cuda=module(empty_cache=lambda: None), float32="fp32"))
    monkeypatch.setitem(sys.modules, "fish_speech", module())
    monkeypatch.setitem(sys.modules, "fish_speech.inference_engine", module(TTSInferenceEngine=Engine))
    monkeypatch.setitem(sys.modules, "fish_speech.models.dac.inference", module(load_model=codec))
    monkeypatch.setitem(sys.modules, "fish_speech.models.text2semantic.inference",
                        module(launch_thread_safe_queue=launch))
    monkeypatch.setitem(sys.modules, "fish_speech.utils.schema", module(
        ServeReferenceAudio=lambda audio, text: module(audio=audio, text=text), ServeTTSRequest=lambda **f: module(**f)))
    monkeypatch.setitem(sys.modules, "loguru", module(logger=module(disable=lambda name: events.append(("quiet", name)))))
    monkeypatch.setitem(sys.modules, "soundfile", module(write=lambda out, samples, rate, **kw: out.write(b"RIFF")))


def test_backend_clones_with_fish_speech_fp32_and_its_emotion_markers(tmp_path, monkeypatch):
    """Décision du 28/12 (banc identité) : Fish Speech S1-mini fp32 clone les répliques, marqueur d'émotion en tête."""
    import gpu_worker.backend as backend_module
    events = []
    fish_modules(monkeypatch, events)
    for name in backend_module.FISH_FILES:
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(backend_module, "FISH_PATH", str(tmp_path))
    backend = GpuBackend()
    assert backend.models()["clone"] == "fishaudio/s1-mini"
    assert backend.clone("Dehors !", "fr", b"RIFF-ref", "Bonjour.", 7, "anger").startswith(b"RIFF")
    assert events.pop(0) == ("quiet", "fish_speech")  # Fish Speech journalise le texte de chaque réplique
    assert events[:3] == [("llama", str(tmp_path), "cuda", "fp32", False),
                          ("codec", "modded_dac_vq", str(tmp_path / "codec.pth")), ("engine", "codec", "fp32", False)]
    assert events[3] == ("speak", "(angry) Dehors !", 7, b"RIFF-ref", "Bonjour.")
    backend.clone("Bonjour.", "fr", b"RIFF-ref", "Bonjour.", 7)
    backend.clone("Un pas de plus.", "fr", b"RIFF-ref", "Bonjour.", 7, "threat")
    backend.clone("Pitié !", "fr", b"RIFF-ref", "Bonjour.", 7, "fear")
    assert [e[1] for e in events[4:]] == ["Bonjour.", "(scornful) Un pas de plus.", "(scared) Pitié !"]
    assert backend.kind == "clone" and len([e for e in events if e[0] == "llama"]) == 1  # modèle gardé entre deux
    backend.unload()  # musique : le fil du modèle de langue s'arrête et rend la carte
    assert events[-1] == ("llama-stopped",) and backend.kind is None


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # le fil simulé meurt exprès
@pytest.mark.parametrize("failure", ["init_fails", "codec_fails"])
def test_a_failed_fish_load_never_holds_the_card(tmp_path, monkeypatch, failure):
    """Modèle de langue qui ne se charge pas (Fish Speech attendrait sans fin) ou codec en échec : la réplique échoue,
    le fil du modèle de langue est arrêté, la carte reste libre pour la demande suivante."""
    import gpu_worker.backend as backend_module
    events = []
    fish_modules(monkeypatch, events, **{failure: True})
    for name in backend_module.FISH_FILES:
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(backend_module, "FISH_PATH", str(tmp_path))
    started = time.monotonic()
    with pytest.raises(RuntimeError):
        GpuBackend().clone("Dehors !", "fr", b"RIFF-ref", "Bonjour.", 7)
    assert time.monotonic() - started < 5
    if failure == "codec_fails":
        assert events[-1] == ("llama-stopped",)


def test_fish_weights_come_from_the_bench_cache_or_the_gated_repository(tmp_path, monkeypatch):
    import types
    import gpu_worker.backend as backend_module
    calls = []
    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(
        snapshot_download=lambda repo, revision, local_dir: calls.append((repo, revision, local_dir)) or local_dir))
    monkeypatch.setattr(backend_module, "FISH_PATH", str(tmp_path / "banc"))
    monkeypatch.setattr(backend_module, "CACHE", str(tmp_path / "cache"))
    assert backend_module.fish_weights() == str(tmp_path / "cache" / "fish") and calls == [
        ("fishaudio/s1-mini", backend_module.FISH_REVISION, str(tmp_path / "cache" / "fish"))]
    (tmp_path / "banc").mkdir()
    for name in backend_module.FISH_FILES:
        (tmp_path / "banc" / name).write_bytes(b"x")
    assert backend_module.fish_weights() == str(tmp_path / "banc") and len(calls) == 1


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


def test_worker_music_route():
    """CDC Musique générée, lot 1 : POST /music rend une boucle WAV et ses mesures, dans la même file que la voix."""
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    response = client.post("/music", json={"prompt": "tavern folk, lute", "seed": 4, "bpm": 112})
    assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
    assert backend.calls[-1] == ("music", "tavern folk, lute", 112, 4)
    assert {name: response.headers[name] for name in ("x-music-seed", "x-loop-seconds", "x-loop-start", "x-loop-cut",
                                                       "x-loop-jump-db", "x-loop-similarity")} == {
        "x-music-seed": "5", "x-loop-seconds": "150.250", "x-loop-start": "0.500", "x-loop-cut": "150.750",
        "x-loop-jump-db": "1.500", "x-loop-similarity": "0.910"}
    assert client.post("/music", json={"prompt": "no loop"}).status_code == 409
    for body in ({"prompt": ""}, {"prompt": "x", "bpm": 10}, {"prompt": "x", "duration": 30}, {"prompt": "x" * 2001}):
        assert client.post("/music", json=body).status_code == 422, body
    failing = TestClient(create_app(FakeBackend(fail=True)))
    error = failing.post("/music", json={"prompt": "SECRET_PROMPT"})
    assert error.status_code == 500 and "SECRET" not in error.text


def test_music_waits_for_the_card_like_voices_and_images():
    backend = FakeBackend(delay=0.05)
    app = create_app(backend)

    async def burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            return await asyncio.gather(
                client.post("/music", json={"prompt": "forest"}),
                client.post("/speech", json={"mode": "design", "text": "Bonjour.", "voice_design": "Voix."}),
                client.post("/image", json={"prompt": "p", "width": 1024, "height": 1024}))

    assert [r.status_code for r in asyncio.run(burst())] == [200] * 3 and not backend.overlap


def test_music_provider_speaks_the_worker_contract():
    backend = FakeBackend()
    transport = httpx.ASGITransport(app=create_app(backend))
    provider = LocalMusicProvider(url="http://gpu:8090", transport=transport)
    result = asyncio.run(provider.generate(MusicRequest(description="taverne", style="folk", bpm=100), seed=8))
    assert backend.calls[-1] == ("music", "taverne, folk, instrumental, loopable background music", 100, 8)
    assert result.seed == 9 and result.loop == {"duration_s": 150.25, "start_s": 0.5, "cut_s": 150.75, "jump_db": 1.5,
                                                "similarity": 0.91}
    with pytest.raises(ProviderError, match="loop_not_found"):
        asyncio.run(provider.generate(MusicRequest(description="no loop"), seed=1))


class Card:
    """torch simulé : compte les vidages de la carte."""
    def __init__(self):
        import types
        self.emptied = 0
        self.cuda = types.SimpleNamespace(empty_cache=self.empty)

    def empty(self):
        self.emptied += 1


def music_process(tmp_path, result, *, code=0, loop=b"RIFF-loop"):
    """Commande qui remplace le processus de la musique : lit la tâche sur stdin, écrit le résultat attendu."""
    script = tmp_path / "fake_music.py"
    script.write_text(
        "import json, pathlib, sys\n"
        "job = json.load(sys.stdin)\n"
        "out = pathlib.Path(job['out'])\n"
        f"(out / 'job.json').write_text(json.dumps(job))\n"
        f"pathlib.Path({str(tmp_path / 'seen.json')!r}).write_text(json.dumps(job))\n"
        f"(out / 'result.json').write_text({json.dumps(result)!r})\n"
        f"(out / 'loop.wav').write_bytes({loop!r})\n"
        # Le prompt cité tel quel, coupé en deux lignes, puis dans le message de l'exception.
        "print('ACE-Step: ' + job['prompt'] + ' ' + job['prompt'][:5] + chr(10) + job['prompt'][5:], file=sys.stderr)\n"
        "print('Traceback (most recent call last):', file=sys.stderr)\n"
        "print('torch.OutOfMemoryError: ' + job['prompt'], file=sys.stderr)\n"
        f"sys.exit({code})\n")
    return [sys.executable, str(script)]


def test_backend_runs_music_in_a_separate_process_after_unloading(tmp_path, monkeypatch, caplog):
    """Cohabitation (banc du 22/12) : la voix est déchargée, puis la musique tourne dans un processus à part."""
    card = Card()
    monkeypatch.setitem(sys.modules, "torch", card)
    backend = GpuBackend()
    backend.kind, backend.model, backend.walls_model = "design", object(), object()
    measures = {"seed": 7, "duration_s": 150.0, "start_s": 0.0, "cut_s": 150.0, "jump_db": 1.0, "similarity": 0.9}
    audio, result = backend.music("forest harp", 70, 7, command=music_process(tmp_path, measures))
    assert (audio, result) == (b"RIFF-loop", measures)
    assert (backend.kind, backend.model, backend.walls_model) == (None, None, None) and card.emptied == 1
    job = json.loads((tmp_path / "seen.json").read_text())
    assert job["prompt"] == "forest harp" and job["bpm"] == 70 and job["seeds"][0] == 7 and job["seeds"][1] != 7
    with pytest.raises(LoopNotFound):
        backend.music("forest", None, 1, command=music_process(tmp_path, {"error": "loop_not_found"}))
    with pytest.raises(RuntimeError):
        backend.music("SECRET_PROMPT", None, 1, command=music_process(tmp_path, {}, code=3))
    assert "music process failed (code 3, torch.OutOfMemoryError)" in caplog.text
    assert "SECRET" not in caplog.text and "PROMPT" not in caplog.text


def test_music_process_tries_another_seed_before_giving_up(tmp_path):
    """MG-8 : sans point de coupe, une autre graine ; sinon `loop_not_found` (la bibliothèque libre reste la source)."""
    np = pytest.importorskip("numpy")
    from gpu_worker import music
    from .test_music_loop import SR, track

    calls = []

    def generate(model, prompt, bpm, seed):
        calls.append(seed)
        audio = track() if seed == 2 else np.zeros((2, SR * 190), dtype=np.float32)
        return audio, SR

    result = music.run({"prompt": "p", "bpm": None, "seeds": [1, 2], "out": str(tmp_path)},
                       engine=(lambda: "model", generate))
    assert calls == [1, 2] and result["seed"] == 2 and 120 <= result["duration_s"] <= 180
    assert (tmp_path / "loop.wav").read_bytes().startswith(b"RIFF")
    calls.clear()
    assert music.run({"prompt": "p", "seeds": [1, 3], "out": str(tmp_path)}, engine=(lambda: "m", generate)) == {
        "error": "loop_not_found"} and calls == [1, 3]


def test_worker_animate_route():
    """ID-14 : POST /animate rend le WebM du portrait qui parle, dans la même file que la voix et l'image."""
    backend = FakeBackend()
    client = TestClient(create_app(backend))
    picture = png(64, 96)
    response = client.post("/animate", json={"image": base64.b64encode(picture).decode(), "seconds": 4.5})
    assert response.status_code == 200 and response.headers["content-type"] == "video/webm"
    assert backend.calls[-1] == ("animate", picture, 4.5)
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 16
    assert client.post("/animate", json={"image": base64.b64encode(jpeg).decode(), "seconds": 1}).status_code == 200
    for body in ({"image": base64.b64encode(picture).decode(), "seconds": 0},
                 {"image": base64.b64encode(picture).decode(), "seconds": 61},
                 {"image": base64.b64encode(b"GIF89a....").decode(), "seconds": 2},
                 {"image": "%%%", "seconds": 2}):
        assert client.post("/animate", json=body).status_code == 422, body
    failing = TestClient(create_app(FakeBackend(fail=True)))
    error = failing.post("/animate", json={"image": base64.b64encode(picture).decode(), "seconds": 2})
    assert error.status_code == 500 and "SECRET" not in error.text


def test_animation_provider_speaks_the_worker_contract():
    backend = FakeBackend()
    provider = LocalAnimationProvider(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(backend)))
    result = asyncio.run(provider.generate(png(32, 48), 2.25))
    assert (result.mime, result.provider, result.model) == ("video/webm", "local-animation", "liveportrait")
    assert result.content == fake_webm() and backend.calls[-1][2] == 2.25


def test_backend_animates_in_a_separate_process_after_unloading(tmp_path, monkeypatch, caplog):
    """LivePortrait tourne dans son propre processus, la voix déchargée ; seul le nom de l'exception est journalisé."""
    card = Card()
    monkeypatch.setitem(sys.modules, "torch", card)
    backend = GpuBackend()
    backend.kind, backend.model, backend.walls_model = "design", object(), object()
    script = tmp_path / "fake_animate.py"
    script.write_text(
        "import json, pathlib, shutil, sys\n"
        "job = json.load(sys.stdin)\n"
        f"pathlib.Path({str(tmp_path / 'seen.json')!r}).write_text(json.dumps(job))\n"
        "assert pathlib.Path(job['source']).read_bytes()[:4] == b'\\x89PNG'\n"
        "(pathlib.Path(job['out']) / 'animation.webm').write_bytes(b'video')\n"
        "if job['seconds'] > 9: print('Traceback' + chr(10) + 'RuntimeError: No face detected', file=sys.stderr); sys.exit(2)\n")
    command = [sys.executable, str(script)]
    assert backend.animate(png(32, 48), 3.5, command=command) == b"video"
    assert (backend.kind, backend.model, backend.walls_model) == (None, None, None) and card.emptied == 1
    assert json.loads((tmp_path / "seen.json").read_text())["seconds"] == 3.5
    with pytest.raises(RuntimeError):
        backend.animate(png(32, 48), 10, command=command)
    assert "animation process failed (code 2, RuntimeError)" in caplog.text and "face" not in caplog.text


def test_animate_process_commands(tmp_path):
    """Vidéo de conduite en aller-retour, répétée jusqu'à la durée ; sortie WebM VP9 lisible par les navigateurs."""
    from gpu_worker import animate
    cycle, loop = animate.driving_commands(Path("/lp/d0.mp4"), 4.5, tmp_path)
    assert "reverse" in " ".join(cycle) and loop[loop.index("-stream_loop") + 1] == "-1"
    assert loop[loop.index("-t") + 1] == "4.500" and loop[-1] == str(tmp_path / "driving.mp4")
    final = animate.final_command(tmp_path / "x.mp4", 4.5, tmp_path / "animation.mp4")
    assert {"yuv420p", "-an", "libvpx-vp9"} <= set(final) and "720" in final[final.index("-vf") + 1]
    (tmp_path / "s0--d0.mp4").write_bytes(b"v")
    (tmp_path / "s0--d0_concat.mp4").write_bytes(b"v")
    assert animate.animated(tmp_path).name == "s0--d0.mp4"


def test_animation_timeout_kills_liveportrait_and_its_children(tmp_path, monkeypatch, caplog):
    """Délai dépassé : animate.py et ce qu'il a lancé (LivePortrait, ffmpeg) quittent la carte avec lui."""
    import os
    from gpu_worker import backend as module
    monkeypatch.setitem(sys.modules, "torch", Card())
    monkeypatch.setattr(module, "ANIMATION_TIMEOUT", 1.0)
    script = tmp_path / "slow_animate.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(tmp_path / 'child.pid')!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n")
    with pytest.raises(RuntimeError):
        GpuBackend().animate(png(32, 48), 2, command=[sys.executable, str(script)])
    pid = int((tmp_path / "child.pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("le processus enfant tourne encore")
    assert "animation process timed out" in caplog.text
