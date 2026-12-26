"""Saisie vocale, lot 1 (CDC Saisie vocale avec Whisper, SV-1 à SV-4, SV-8 à SV-11) : transcription synchrone,
vocabulaire du joueur, audio jamais conservé, priorité « en direct » sur la carte, réponse « saturé » bornée."""
import asyncio
import base64
from dataclasses import replace
import json
import logging
from pathlib import Path
import sys
import threading
import time

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from rpg_media.api.app import create_app
from rpg_media.core.observability import JOURNAL
from rpg_media.providers.images import ProviderError
from rpg_media.providers.registry import ProviderRegistry, transcriber_from_env
from rpg_media.providers.transcription import FakeTranscriber, LocalTranscriber
from .test_gpu_worker import FakeBackend
from .test_piper_speech import wav
from .test_storage import headers, settings  # noqa: F401 (fixture)

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker.app import PriorityLock, create_app as create_worker  # noqa: E402
from gpu_worker.backend import GpuBackend  # noqa: E402

MARKER = b"AUDIO-SECRET-7f3a9c"


def speech(marker=MARKER):
    """WAV valide qui porte un marqueur unique : on le cherche ensuite partout (disque, base, journaux)."""
    return wav(4410) + marker * 8


class Transcribing(FakeBackend):
    """Moteur factice du serveur GPU, avec Whisper : décode (durée tirée de la taille) et transcrit avec le vocabulaire."""

    def __init__(self, seconds=3.0, **kwargs):
        super().__init__(**kwargs)
        self.seconds = seconds

    def models(self):
        return {**super().models(), "transcription": "fake-whisper"}

    def transcription_seconds(self):
        return 0.05

    def decode(self, audio):
        if not audio.startswith(b"RIFF"):
            raise ValueError("not audio " + audio[:40].hex())
        return ("samples", len(audio)), self.seconds

    def transcribe(self, samples, lang, vocabulary):
        self.work("transcribe", lang, tuple(vocabulary))
        name = vocabulary[0] if vocabulary else "le tavernier"
        return f"Je demande à {name} s'il a vu passer Brann." if lang == "fr" else f"I ask {name} about Brann."


def worker_body(audio=None, **changes):
    return {"audio": base64.b64encode(speech() if audio is None else audio).decode(), "lang": "fr",
            "vocabulary": ["Brann", "Ysolde"], "budget_s": 1.0, **changes}


# --- Serveur GPU -------------------------------------------------------------------------------------------------


def test_priority_lock_serves_live_before_waiting_jobs_without_interrupting():
    lock, order = PriorityLock(), []
    assert lock.acquire()  # une image en cours
    threads = [threading.Thread(target=lambda name=name, priority=priority: (
        lock.acquire(priority), order.append(name), time.sleep(0.01), lock.release()))
        for name, priority in (("image-2", 1), ("image-3", 1), ("live", 0))]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    assert order == [] and lock.locked()  # rien n'interrompt le calcul en cours
    lock.release()
    for thread in threads:
        thread.join(2)
    assert order == ["live", "image-2", "image-3"] and not lock.locked()


def test_priority_lock_gives_up_after_its_wait_and_frees_its_place():
    lock = PriorityLock()
    assert lock.acquire()
    start = time.monotonic()
    assert lock.acquire(0, timeout=0.1) is False
    assert 0.09 <= time.monotonic() - start < 1
    lock.release()
    assert lock.acquire(1, timeout=0.1)  # la place abandonnée ne bloque personne
    lock.release()


def test_worker_transcribes_with_the_vocabulary():
    backend = Transcribing()
    client = TestClient(create_worker(backend))
    response = client.post("/transcribe", json=worker_body())
    assert response.status_code == 200, response.text
    assert response.json() == {"text": "Je demande à Brann s'il a vu passer Brann.", "model": "fake-whisper"}
    assert backend.calls[-1] == ("transcribe", "fr", ("Brann", "Ysolde"))
    assert client.get("/health").json()["models"]["transcription"] == "fake-whisper"


def test_worker_transcription_validation():
    backend = Transcribing()
    client = TestClient(create_worker(backend))
    for body in (worker_body(audio=b"MP3...."), worker_body() | {"audio": "!!"}, worker_body() | {"lang": "de"},
                 worker_body() | {"vocabulary": ["x" * 81]}, worker_body() | {"vocabulary": ["n"] * 101},
                 worker_body() | {"budget_s": 30}, worker_body() | {"extra": 1}):
        response = client.post("/transcribe", json=body)
        assert response.status_code == 422, body
        assert MARKER.hex() not in response.text and "not audio" not in response.text
    too_long = TestClient(create_worker(Transcribing(seconds=30.5))).post("/transcribe", json=worker_body())
    assert too_long.status_code == 422 and too_long.json()["detail"] == "audio_too_long"
    assert backend.calls == []


def test_worker_answers_saturated_when_the_card_stays_busy():
    """SV-11 : une image occupe la carte plus longtemps que l'attente permise → 503 « saturated », sans attendre la fin."""
    backend = Transcribing(delay=0.6)
    app = create_worker(backend)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            image = asyncio.create_task(client.post("/image", json={"prompt": "p", "width": 1024, "height": 1024}))
            await asyncio.sleep(0.1)
            start = time.monotonic()
            live = await client.post("/transcribe", json=worker_body(budget_s=0.25))
            return live, time.monotonic() - start, await image

    live, waited, image = asyncio.run(scenario())
    assert live.status_code == 503 and live.json()["detail"] == "saturated" and waited < 0.5
    assert image.status_code == 200 and [call[0] for call in backend.calls] == ["image"]


def test_live_transcription_passes_before_queued_images():
    """SV-10 : demandée pendant une file d'images, la transcription passe juste après l'image en cours."""
    backend = Transcribing(delay=0.3)
    app = create_worker(backend)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            images = []
            for index in range(3):
                images.append(asyncio.create_task(client.post("/image", json={"prompt": f"p{index}", "width": 1024,
                                                                             "height": 1024})))
                await asyncio.sleep(0.1)
            live = await client.post("/transcribe", json=worker_body(budget_s=5))
            return live, await asyncio.gather(*images)

    live, images = asyncio.run(scenario())
    assert live.status_code == 200 and all(image.status_code == 200 for image in images)
    assert [call[0] if call[0] != "image" else call[1] for call in backend.calls] == ["p0", "transcribe", "p1", "p2"]
    assert not backend.overlap


def test_worker_transcription_errors_never_carry_the_audio(caplog):
    backend = Transcribing(fail=True)
    client = TestClient(create_worker(backend))
    with caplog.at_level(logging.DEBUG):
        response = client.post("/transcribe", json=worker_body())
        rejected = client.post("/transcribe", json=worker_body(audio=b"OGG" + MARKER))
    assert response.status_code == 500 and response.json()["detail"] == "generation_failed"
    assert rejected.status_code == 422 and rejected.json()["detail"] == "invalid_audio"
    for text in (caplog.text, response.text, rejected.text):
        assert MARKER.decode() not in text and MARKER.hex() not in text and "SECRET" not in text


def test_backend_swaps_whisper_with_the_voice_and_keeps_it_beside_images(monkeypatch):
    """Banc du 26/12 : Whisper int8 reste à côté du modèle d'images ; la voix fp32 et Whisper se remplacent."""
    import types
    events = []

    class Whisper:
        def __init__(self, path, device, compute_type):
            events.append(("load-whisper", path, device, compute_type))
            self.model = types.SimpleNamespace(unload_model=lambda: events.append(("unload-whisper",)))

        def transcribe(self, samples, **options):
            events.append(("transcribe", options.get("language"), options.get("initial_prompt"),
                           options["beam_size"], options["condition_on_previous_text"]))
            return iter([types.SimpleNamespace(text=" Bonjour Brann. "), types.SimpleNamespace(text="Oui.")]), None

    torch = types.SimpleNamespace(cuda=types.SimpleNamespace(empty_cache=lambda: None), float32="fp32")
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Whisper))
    monkeypatch.setitem(sys.modules, "qwen_tts", types.SimpleNamespace(Qwen3TTSModel=types.SimpleNamespace(
        from_pretrained=lambda name, **kwargs: events.append(("load-voice", name)) or "voice")))
    backend = GpuBackend()
    assert backend.models()["transcription"] == "large-v3-turbo"
    assert backend.transcribe("samples", "fr", ["Brann", "Ysolde"]) == "Bonjour Brann. Oui."
    assert events[:2] == [("load-whisper", "large-v3-turbo", "cuda", "int8"),
                          ("transcribe", "fr", "Partie de jeu de rôle. Noms propres : Brann, Ysolde.", 5, False)]
    backend.transcribe("samples", "en", [])
    assert events[2] == ("transcribe", "en", None, 5, False)  # sans vocabulaire, aucune invite ; modèle déjà chargé
    monkeypatch.setitem(sys.modules, "diffusers", types.SimpleNamespace(StableDiffusionPipeline=types.SimpleNamespace(
        from_pretrained=lambda name, **kwargs: events.append(("load-image",)) or types.SimpleNamespace(
            to=lambda device: None, enable_vae_slicing=lambda: None))))
    backend.load("image")
    assert events[3:] == [("load-image",)] and backend.whisper is not None and backend.transcription_seconds() == 1.0
    del events[3]
    backend.load("design")
    assert events[3:] == [("unload-whisper",), ("load-voice", backend.models()["design"])]
    backend.transcribe("samples", "fr", ["Brann"])
    assert backend.kind is None and events[5][0] == "load-whisper"  # permutation : la voix est rendue d'abord
    backend.load("design")
    assert backend.transcription_seconds() == 3.0  # la prochaine phrase devra recharger Whisper
    backend.transcribe("samples", "fr", [])
    backend.unload()  # musique : la carte entière est rendue
    assert events[-1] == ("unload-whisper",) and backend.whisper is None


# --- rpg-media --------------------------------------------------------------------------------------------------


async def membership(principal, campaign):
    if not campaign:
        return "active"
    roles = {"service/table": "gm", "user/alice": "player", "user/gm": "gm"} if campaign == "campaign/alpha" else {}
    return roles.get(principal["sub"])


@pytest.fixture
def media(settings, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))
    backend = Transcribing()

    def build(transcriber=None, **kwargs):
        if transcriber is None:
            transcriber = LocalTranscriber(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_worker(backend)))
        elif transcriber is False:  # rien de configuré (pas de PC, pas de faux)
            transcriber = None
        app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=path),
                         providers=ProviderRegistry({}), membership=kwargs.pop("membership", membership),
                         run_worker=False, transcriber=transcriber, **kwargs)
        return TestClient(app)

    return build, key, backend


def table(key):
    return headers(key, sub="service/table", role="gm", scope="media:generate", token_use="service", roles=["service"])


def request_body(audio=None, **changes):
    return {"campaign_ref": "campaign/alpha", "player_sub": "user/alice", "lang": "fr",
            "vocabulary": ["Brann", "Ysolde"], "audio": base64.b64encode(speech() if audio is None else audio).decode(),
            **changes}


def test_table_transcribes_a_player_sentence_with_known_names(media):
    build, key, backend = media
    with build() as client:
        response = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
    assert response.status_code == 200, response.text
    assert response.json() == {"text": "Je demande à Brann s'il a vu passer Brann.", "lang": "fr",
                               "provider": "local-whisper", "model": "fake-whisper", "external": False}
    assert response.headers["cache-control"] == "no-store"
    # SV-8 : seuls les noms envoyés par la table (ceux que le joueur connaît) vont à Whisper, rien d'autre.
    assert backend.calls == [("transcribe", "fr", ("Brann", "Ysolde"))]


def test_vocabulary_is_cleaned_and_never_completed(media):
    build, key, backend = media
    with build() as client:
        body = request_body(vocabulary=[" Brann ", "Brann", "", "Ysolde"], lang="en")
        assert client.post("/api/v1/transcriptions", json=body, headers=table(key)).status_code == 200
        assert client.post("/api/v1/transcriptions", json=request_body(vocabulary=[]), headers=table(key)).status_code == 200
    assert backend.calls == [("transcribe", "en", ("Brann", "Ysolde")), ("transcribe", "fr", ())]


def test_only_a_member_of_the_campaign_gets_a_transcription(media):
    build, key, backend = media
    with build() as client:
        for body, auth in ((request_body(player_sub="user/mallory"), table(key)),  # pas membre
                           (request_body(campaign_ref="campaign/other"), table(key)),  # la table n'y est pas MJ
                           (request_body(), headers(key, sub="user/alice", role="player", scope="media:generate")),
                           (request_body(), headers(key, sub="service/codex", role="gm", scope="media:generate",
                                                    token_use="service", roles=["service"])),
                           (request_body(), headers(key, sub="service/table", role="gm", scope="media:read",
                                                    token_use="service", roles=["service"]))):
            assert client.post("/api/v1/transcriptions", json=body, headers=auth).status_code == 403, (body, auth)
        assert client.post("/api/v1/transcriptions", json=request_body()).status_code == 401
        gm = request_body(player_sub="user/gm")
        assert client.post("/api/v1/transcriptions", json=gm, headers=table(key)).status_code == 200
    assert len(backend.calls) == 1


def test_audio_is_never_kept_on_disk_in_the_database_or_in_the_logs(media, settings, caplog, tmp_path, monkeypatch):
    """SV-9 : après la transcription, aucun octet de l'audio ne reste dans les fichiers, la base ou les journaux."""
    import tempfile
    build, key, _ = media
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # un fichier temporaire tomberait aussi sous tmp_path
    encoded = base64.b64encode(speech())
    with caplog.at_level(logging.DEBUG), build() as client:
        assert client.post("/api/v1/transcriptions", json=request_body(), headers=table(key)).status_code == 200
        client.post("/api/v1/transcriptions", json=request_body(audio=b"\x00" + MARKER * 4), headers=table(key))
        client.post("/api/v1/transcriptions", json=request_body(player_sub="user/mallory"), headers=table(key))
    for path in tmp_path.rglob("*"):
        if path.is_file() and path.name != "public.json":
            content = path.read_bytes()
            assert MARKER not in content and encoded[:64] not in content, path
    for text in (caplog.text, JOURNAL.read(0, 5000)):
        assert MARKER.decode() not in text and encoded[:64].decode() not in text and "Brann" not in text


def test_invalid_audio_is_refused_before_the_card(media):
    build, key, backend = media
    with build() as client:
        for audio, code in ((b"\x00\x01" + MARKER, "audio_invalid"), (b"", "audio_invalid"),
                            (b"RIFF" + b"\x00" * (2 * 1024 * 1024), "audio_too_large")):
            response = client.post("/api/v1/transcriptions", json=request_body(audio=audio), headers=table(key))
            assert response.status_code in (413, 422) and response.json()["error"]["details"][0]["code"] == code, code
        assert client.post("/api/v1/transcriptions", json=request_body() | {"audio": "%%"}, headers=table(key)).status_code == 422
        long = build(LocalTranscriber(url="http://gpu:8090",
                                      transport=httpx.ASGITransport(app=create_worker(Transcribing(seconds=31)))))
        response = long.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
        assert response.status_code == 422 and response.json()["error"]["details"][0]["code"] == "audio_too_long"
    assert backend.calls == []


@pytest.mark.parametrize("signature", [b"OggS\x00", b"\x1aE\xdf\xa3\x01", b"\x00\x00\x00\x1cftypM4A "])
def test_browser_recording_formats_are_accepted(media, signature):
    """Ce que MediaRecorder produit : WebM/Opus (Chrome, Firefox), Ogg, MP4/AAC (Safari) ; décodés sur le PC."""
    build, key, _ = media
    sent = []

    class Spy(FakeTranscriber):
        async def transcribe(self, audio, lang, vocabulary, **options):
            sent.append(audio[:12])
            return await super().transcribe(audio, lang, vocabulary, **options)

    with build(Spy()) as client:
        response = client.post("/api/v1/transcriptions", json=request_body(audio=signature + b"\x00" * 64), headers=table(key))
    assert response.status_code == 200 and sent == [(signature + b"\x00" * 64)[:12]]


def test_busy_card_answers_saturated_within_the_bound(media):
    """SV-11 : carte occupée → 503 `transcription_saturated` dans le délai, l'appelant bascule (navigateur, clavier)."""
    build, key, _ = media
    backend = Transcribing(delay=1.5)
    worker = create_worker(backend)
    transcriber = LocalTranscriber(url="http://gpu:8090", transport=httpx.ASGITransport(app=worker), timeout=1.0,
                                   margin=0.5)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker), base_url="http://gpu") as client:
            image = asyncio.create_task(client.post("/image", json={"prompt": "p", "width": 1024, "height": 1024}))
            await asyncio.sleep(0.1)
            start = time.monotonic()
            with pytest.raises(ProviderError, match="transcription_saturated"):
                await transcriber.transcribe(speech(), "fr", [])
            waited = time.monotonic() - start
            await image
            return waited

    assert asyncio.run(scenario()) < 1.0
    slow = LocalTranscriber(url="http://gpu:8090", timeout=0.2, margin=0.1,
                            transport=httpx.ASGITransport(app=create_worker(Transcribing(delay=0.5))))
    with build(slow) as client:  # la transcription elle-même dépasse le délai : saturé aussi, jamais d'attente au-delà
        response = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
    assert response.status_code == 503 and response.json()["error"]["details"][0]["code"] == "transcription_saturated"


def test_unavailable_or_outdated_card(media, monkeypatch):
    build, key, _ = media
    monkeypatch.delenv("MEDIA_LOCAL_GPU_URL", raising=False)
    monkeypatch.delenv("MEDIA_TRANSCRIPTION_PROVIDER", raising=False)

    async def down(request):
        raise httpx.ConnectError("down")

    def outdated(request):  # serveur d'avant ce lot : pas de /transcribe
        return httpx.Response(404, json={"detail": "Not Found"})

    for transport in (httpx.MockTransport(down), httpx.MockTransport(outdated)):
        with build(LocalTranscriber(url="http://gpu:8090", transport=transport)) as client:
            response = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
        assert response.status_code == 503
        assert response.json()["error"]["details"][0]["code"] == "transcription_unavailable"
    with build(False) as client:  # aucun PC configuré
        response = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
    assert response.status_code == 503 and response.json()["error"]["details"][0]["code"] == "transcription_unavailable"


def test_quota_per_player(media):
    build, key, backend = media
    with build(transcription_per_minute=2) as client:
        statuses = [client.post("/api/v1/transcriptions", json=request_body(), headers=table(key)).status_code
                    for _ in range(3)]
        other = client.post("/api/v1/transcriptions", json=request_body(player_sub="user/gm"), headers=table(key))
    assert statuses == [200, 200, 429] and other.status_code == 200 and len(backend.calls) == 3


def test_transcriber_from_env(monkeypatch):
    monkeypatch.delenv("MEDIA_LOCAL_GPU_URL", raising=False)
    monkeypatch.delenv("MEDIA_TRANSCRIPTION_PROVIDER", raising=False)
    assert transcriber_from_env() is None
    monkeypatch.setenv("MEDIA_LOCAL_GPU_URL", "http://pc-gtx1080:8090")
    local = transcriber_from_env()
    assert isinstance(local, LocalTranscriber) and (local.timeout, local.budget) == (4.0, 3.5)
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_PROVIDER", "fake")
    assert isinstance(transcriber_from_env(), FakeTranscriber)
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_PROVIDER", "whisper-api")
    with pytest.raises(ValueError):
        transcriber_from_env()


def test_fake_transcriber_for_the_other_services():
    """`fake-transcription` (tests de la table, démo de recette sans PC) : texte stable, premier nom du vocabulaire."""
    result = asyncio.run(FakeTranscriber().transcribe(speech(), "fr", ["Brann"]))
    assert (result.text, result.provider, result.external) == ("Je m'approche et je parle à Brann.", "fake-transcription", False)
    assert asyncio.run(FakeTranscriber().transcribe(speech(), "en", [])).text == "I step forward and speak."


def test_worker_gives_up_when_the_card_changes_to_a_slower_state():
    """Carte obtenue trop tard pour la phrase (la voix s'est chargée entre-temps) : « saturé » plutôt qu'un calcul jeté."""
    backend = Transcribing(delay=0.4)
    backend.transcription_seconds = lambda: backend.cost
    backend.cost = 0.1
    image = backend.image

    def image_then_voice(*args):
        result = image(*args)
        backend.cost = 0.9  # la permutation coûtera plus que le temps restant
        return result

    backend.image = image_then_voice
    app = create_worker(backend)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gpu") as client:
            running = asyncio.create_task(client.post("/image", json={"prompt": "p", "width": 1024, "height": 1024}))
            await asyncio.sleep(0.1)
            live = await client.post("/transcribe", json=worker_body(budget_s=1.0))
            return live, await running

    live, image_response = asyncio.run(scenario())
    assert live.status_code == 503 and live.json()["detail"] == "saturated" and image_response.status_code == 200
    assert [call[0] for call in backend.calls] == ["image"]


def test_whisper_is_reloaded_after_music():
    """La musique rend toute la carte : Whisper est rechargé derrière elle, pour que la phrase suivante tienne en 4 s."""
    backend = Transcribing()
    warmed = threading.Event()
    backend.warm = warmed.set
    with TestClient(create_worker(backend)) as client:
        warmed.wait(2)
        warmed.clear()  # chargement au démarrage
        assert client.post("/music", json={"prompt": "forest", "seed": 1}).status_code == 200
        assert warmed.wait(2)


def test_slow_hub_still_answers_saturated_within_the_bound():
    """Le délai couvre tout l'appel, contrôles du hub compris : jamais d'attente au-delà (SV-11)."""
    from rpg_media.core.transcription import Transcription, TranscriptionRequest

    class Queue:
        async def authorize(self, principal, campaign, submitting=False):
            return "gm"

        async def membership(self, principal, campaign):
            await asyncio.sleep(2)
            return "player"

    transcriber = LocalTranscriber(url="http://gpu:8090", timeout=0.3, margin=0.1,
                                   transport=httpx.ASGITransport(app=create_worker(Transcribing())))
    service = Transcription(Queue(), transcriber)
    start = time.monotonic()
    with pytest.raises(ProviderError, match="transcription_saturated"):
        asyncio.run(service.transcribe(TranscriptionRequest(**request_body()), {"sub": "service/table"}))
    assert time.monotonic() - start < 1


def test_saturated_sentences_do_not_use_the_quota(media):
    build, key, _ = media
    busy = LocalTranscriber(url="http://gpu:8090", transport=httpx.MockTransport(
        lambda request: httpx.Response(503, json={"detail": "saturated"})))
    with build(busy, transcription_per_minute=1) as client:
        for _ in range(3):
            response = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
            assert response.json()["error"]["details"][0]["code"] == "transcription_saturated"


def test_card_gets_only_the_time_left_after_the_hub_and_quota_is_refunded():
    """Hub lent : le PC reçoit le temps restant ; coupé par le délai global, la phrase ne compte pas dans le quota."""
    from rpg_media.core.transcription import Transcription, TranscriptionRequest
    budgets = []

    class Queue:
        delay = 0.2

        async def authorize(self, principal, campaign, submitting=False):
            return "gm"

        async def membership(self, principal, campaign):
            await asyncio.sleep(self.delay)
            return "player"

    def worker(request):
        budgets.append(json.loads(request.content)["budget_s"])
        return httpx.Response(200, json={"text": "ok", "model": "fake-whisper"})

    queue = Queue()
    service = Transcription(queue, LocalTranscriber(url="http://gpu:8090", timeout=1.0, margin=0.2,
                                                    transport=httpx.MockTransport(worker)), per_minute=1)
    body, table_sub = TranscriptionRequest(**request_body()), {"sub": "service/table"}
    assert asyncio.run(service.transcribe(body, table_sub)).text == "ok"
    assert 0.5 < budgets[0] <= 0.6  # 1 s - 0,2 s de hub - 0,2 s de marge
    service.recent.clear()
    queue.delay = 0.9  # plus assez de temps : refus sans appeler le PC, rien n'est décompté
    for _ in range(2):
        with pytest.raises(ProviderError, match="transcription_saturated"):
            asyncio.run(service.transcribe(body, table_sub))
    assert len(budgets) == 1 and not any(service.recent.values())
