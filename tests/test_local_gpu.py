"""CDC identité des PNJ, lot 1 : fournisseur local (serveur GTX 1080) voix + images, cache, coût 0 et repli."""
import asyncio
import base64
import io
import json

import httpx
import pytest
from pydantic import ValidationError
from PIL import Image
from sqlmodel import Session

from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue
from rpg_media.core.models import Asset
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import ImageRequest, OpenRouterImageProvider, ProviderError
from rpg_media.providers.local_gpu import LocalImageProvider, LocalSpeechProvider
from rpg_media.providers.piper_speech import PiperSpeechProvider
from rpg_media.providers.registry import ProviderRegistry, configured_providers, image_provider_key
from rpg_media.providers.speech import SpeechRequest
from .test_piper_speech import Piper, wav


def run(coro):
    return asyncio.run(coro)


def png(width, height):
    output = io.BytesIO()
    Image.new("RGB", (width, height), (90, 60, 30)).save(output, format="PNG")
    return output.getvalue()


class Gpu:
    """Le contrat du serveur local : GET /health, POST /speech -> WAV, POST /image -> PNG."""
    def __init__(self, up=True):
        self.up, self.calls = up, []

    def __call__(self, request):
        if not self.up:
            raise httpx.ConnectError("down")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/speech":
            return httpx.Response(200, content=wav(), headers={"content-type": "audio/wav"})
        return httpx.Response(200, content=png(body["width"], body["height"]), headers={"content-type": "image/png"})

    def speech(self, **kwargs):
        return LocalSpeechProvider(url="http://gpu:8090", transport=httpx.MockTransport(self), **kwargs)

    def image(self, **kwargs):
        return LocalImageProvider(url="http://gpu:8090", transport=httpx.MockTransport(self), **kwargs)


DESIGN = "Voix d'homme âgé, grave et rocailleuse, ton bourru."


def test_speech_request_new_fields_keep_old_fingerprints():
    plain = SpeechRequest(text="Bonjour.", format="wav")
    # Les champs du lot 1 n'apparaissent que s'ils sont remplis : les empreintes existantes ne changent pas.
    assert set(plain.model_dump(mode="json")) == {"text", "voice_id", "lang", "character_ref", "format"}
    design = SpeechRequest(text="Bonjour.", format="wav", voice_design=DESIGN, seed=3)
    assert design.model_dump(mode="json")["voice_design"] == DESIGN and design.model_dump()["seed"] == 3
    with pytest.raises(ValueError):
        SpeechRequest(text="x", voice_design=DESIGN, reference_asset_id="asset/" + "0" * 36, reference_text="x")
    with pytest.raises(ValueError):
        SpeechRequest(text="x", reference_asset_id="asset/00000000-0000-0000-0000-000000000000")
    assert set(ImageRequest(type="portrait", prompt="x", width=64, height=64).model_dump()) == {
        "type", "prompt", "width", "height", "lang", "grid"}


def test_local_speech_design_and_clone():
    gpu = Gpu()
    provider = gpu.speech()
    result = run(provider.generate(SpeechRequest(text="Encore des voyageurs ?", lang="fr", format="wav",
                                                 voice_design=DESIGN, seed=7)))
    assert result.mime == "audio/wav" and result.provider == "local-speech" and result.cost_amount == 0
    assert gpu.calls[-1] == ("POST", "/speech", {"mode": "design", "text": "Encore des voyageurs ?", "lang": "fr",
                                                 "seed": 7, "voice_design": DESIGN})
    clone = SpeechRequest(text="Pas un pas de plus !", lang="fr", format="wav",
                          reference_asset_id="asset/00000000-0000-0000-0000-000000000001", reference_text="Référence.")
    run(provider.generate(clone, reference_audio=b"RIFF-ref"))
    body = gpu.calls[-1][2]
    assert body["mode"] == "clone" and body["reference_text"] == "Référence."
    assert base64.b64decode(body["reference_audio"]) == b"RIFF-ref" and "reference_asset_id" not in body
    assert provider.cost_upper_bound(clone) == 0
    with pytest.raises(ProviderError, match="unsupported_voice"):
        provider.validate_format(SpeechRequest(text="Sans voix.", format="wav"))
    with pytest.raises(ProviderError, match="unsupported_format"):
        provider.validate_format(SpeechRequest(text="x", format="mp3", voice_design=DESIGN))
    with pytest.raises(ProviderError, match="unsupported_voice"):
        run(provider.generate(clone))  # une référence sans son audio n'est jamais envoyée


def test_local_image_generates_png_at_requested_size():
    gpu = Gpu()
    provider = gpu.image()
    request = ImageRequest(type="portrait", prompt="grumpy dwarf", width=1024, height=1024, seed=11)
    result = run(provider.generate(request))
    assert result.provider == "local-image" and result.cost_amount == 0 and result.mime == "image/png"
    assert gpu.calls[-1] == ("POST", "/image", {"prompt": "grumpy dwarf", "width": 1024, "height": 1024, "seed": 11})
    with pytest.raises(ProviderError, match="unsupported_format"):
        provider.validate_format(ImageRequest(type="portrait", prompt="x", width=512, height=700))


def test_local_failures_are_opaque_and_health_check():
    down = Gpu(up=False)
    assert run(down.speech().available()) is False
    with pytest.raises(ProviderError, match="provider_unavailable") as error:
        run(down.speech().generate(SpeechRequest(text="SECRET_LINE", format="wav", voice_design=DESIGN)))
    assert "SECRET_LINE" not in str(error.value)
    assert run(Gpu().image().available()) is True
    broken = LocalImageProvider(url="http://gpu:8090", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert run(broken.available()) is False
    with pytest.raises(ProviderError, match="provider_unavailable"):
        run(broken.generate(ImageRequest(type="portrait", prompt="x", width=1024, height=1024)))
    wrong = LocalImageProvider(url="http://gpu:8090", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=png(64, 64))))
    with pytest.raises(ProviderError, match="unsupported_format"):
        run(wrong.generate(ImageRequest(type="portrait", prompt="x", width=1024, height=1024)))
    for url in ("ftp://gpu", "http://u:p@gpu:8090", "http://gpu:8090/x", ""):
        with pytest.raises(ProviderError):
            LocalSpeechProvider(url=url)


def test_registry_enables_local_gpu(monkeypatch):
    monkeypatch.delenv("MEDIA_LOCAL_GPU_URL", raising=False)
    assert "local-speech" not in configured_providers()
    monkeypatch.setenv("MEDIA_LOCAL_GPU_URL", "http://pc-gtx1080:8090")
    monkeypatch.setenv("MEDIA_LOCAL_GPU_TIMEOUT", "900")
    providers = configured_providers()
    assert isinstance(providers["local-speech"], LocalSpeechProvider) and isinstance(providers["local-image"], LocalImageProvider)
    assert providers["local-image"].timeout == 900


# --- File de jobs : cache par empreinte, coût 0, repli ---------------------------------------------------------

OWNER = {"sub": "user/alice", "token_use": "user", "campaigns": {"campaign/alpha": "gm"}, "scope": ["media:read", "media:generate"]}


async def membership(principal, campaign):
    return principal["campaigns"].get(campaign)


@pytest.fixture
def store(tmp_path):
    value = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    yield value
    value.close()


def queue_with(store, **providers):
    return JobQueue(store, ProviderRegistry(providers), membership=membership)


def done(queue, job):
    run(queue.run_one())
    finished = queue.get(job.id.removeprefix("job/"), OWNER)
    assert finished.status == "done", finished.error_code
    with Session(queue.store.engine) as session:
        return [session.get(Asset, ident) for ident in finished.asset_ids]


def speech(**fields):
    return Generation(speech={"lang": "fr", "format": "wav", **fields}, provider="default", campaign_ref="campaign/alpha")


def test_design_then_clone_through_the_queue_with_cache(store):
    gpu = Gpu()
    queue = queue_with(store, **{"local-speech": gpu.speech()})
    job = run(queue.submit(speech(text="Encore des voyageurs ?", voice_design=DESIGN, seed=1), OWNER))
    assert job.request["provider"] == "local-speech"
    [reference] = done(queue, job)
    assert reference.provider == "local-speech" and reference.cost_amount == 0 and reference.type == "voice"
    # Même demande : le cache renvoie le même job, sans nouvel appel au serveur.
    calls = len(gpu.calls)
    assert run(queue.submit(speech(text="Encore des voyageurs ?", voice_design=DESIGN, seed=1), OWNER)).id == job.id
    # Une autre graine est une autre candidate (CDC : 3 à 5 voix proposées).
    candidate = run(queue.submit(speech(text="Encore des voyageurs ?", voice_design=DESIGN, seed=2), OWNER))
    assert candidate.id != job.id and len([c for c in gpu.calls[calls:] if c[1] == "/speech"]) == 0
    done(queue, candidate)
    clone = run(queue.submit(speech(text="Pas un pas de plus !", reference_asset_id=reference.id,
                                    reference_text="Encore des voyageurs ?"), OWNER))
    assert clone.request["reference"] == {"asset_id": reference.id, "sha256": reference.content_sha256}
    [line] = done(queue, clone)
    assert line.provider == "local-speech"
    body = gpu.calls[-1][2]
    assert body["mode"] == "clone" and base64.b64decode(body["reference_audio"]) == store.blob_path(reference).read_bytes()


def test_signature_line_emotion_reaches_the_local_server_and_the_fingerprint(store):
    gpu = Gpu()
    queue = queue_with(store, **{"local-speech": gpu.speech()})
    reference = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="r", owner_sub="user/alice",
                             campaign_ref="campaign/alpha", provider="local-speech")
    line = dict(text="Dehors !", reference_asset_id=reference.id, reference_text="x")
    plain = run(queue.submit(speech(**line), OWNER))
    assert "emotion" not in plain.request["speech"]  # absente : l'empreinte des répliques sans émotion ne change pas
    done(queue, plain)
    assert "emotion" not in gpu.calls[-1][2]
    angry = run(queue.submit(speech(**line, emotion="anger"), OWNER))
    assert angry.id != plain.id and angry.request["speech"]["emotion"] == "anger"
    done(queue, angry)
    assert gpu.calls[-1][2]["emotion"] == "anger"
    with pytest.raises(ValidationError):  # le marqueur ne sert qu'au clonage d'une voix confirmée
        speech(text="Bonjour.", voice_design=DESIGN, emotion="fear")
    with pytest.raises(ValidationError):
        speech(**line, emotion="joy")


def test_clone_fallback_drops_the_emotion(store):
    registry = ProviderRegistry({"local-speech": Gpu(up=False).speech(), "piper-speech": Piper().provider()})
    queue = JobQueue(store, registry, membership=membership)
    reference = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="r", owner_sub="user/alice",
                             campaign_ref="campaign/alpha", provider="local-speech")
    job = run(queue.submit(speech(text="Dehors !", reference_asset_id=reference.id, reference_text="x",
                                  emotion="anger"), OWNER))
    assert job.request["provider"] == "piper-speech" and "emotion" not in job.request["speech"]


def test_clone_reference_must_be_a_voice_the_caller_controls(store):
    gpu = Gpu()
    queue = queue_with(store, **{"local-speech": gpu.speech()})
    other = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="x", owner_sub="user/bob",
                         campaign_ref="campaign/other", provider="local-speech")
    with pytest.raises(JobError, match="reference_not_found"):
        run(queue.submit(speech(text="Bonjour.", reference_asset_id=other.id, reference_text="x"), OWNER))
    # Un joueur ne clone pas la voix d'un PNJ, même révélée.
    revealed = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="y", owner_sub="user/alice",
                            campaign_ref="campaign/alpha", provider="local-speech", revealed=True)
    player = {**OWNER, "sub": "user/paul", "campaigns": {"campaign/alpha": "player"}}
    with pytest.raises(JobError, match="reference_not_found"):
        run(queue.submit(speech(text="Bonjour.", reference_asset_id=revealed.id, reference_text="x"), player))
    picture = store.create(png(64, 64), type="portrait", mime="image/png", request_fingerprint="z", owner_sub="user/alice",
                           campaign_ref="campaign/alpha", provider="fake")
    with pytest.raises(JobError, match="reference_not_found"):
        run(queue.submit(speech(text="Bonjour.", reference_asset_id=picture.id, reference_text="x"), OWNER))


def test_design_is_never_split_and_needs_a_local_provider(store):
    queue = queue_with(store, **{"local-speech": Gpu().speech()})
    with pytest.raises(JobError, match="speech_too_long"):
        run(queue.submit(speech(text="Mot. " * 300, voice_design=DESIGN), OWNER))
    piper = queue_with(store, **{"piper-speech": Piper().provider()})
    with pytest.raises(JobError, match="unsupported_operation"):
        run(piper.submit(Generation(speech={"text": "x", "format": "wav", "voice_design": DESIGN},
                                    provider="piper-speech", campaign_ref="campaign/alpha"), OWNER))


def test_fallback_when_local_server_is_stopped(store):
    piper = Piper()
    queue = queue_with(store, **{"local-speech": Gpu(up=False).speech(), "piper-speech": piper.provider()})
    reference = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="r", owner_sub="user/alice",
                             campaign_ref="campaign/alpha", provider="local-speech")
    # Réplique clonée, serveur arrêté : repli sur une voix générique, sans les champs propres au clonage.
    job = run(queue.submit(speech(text="Pas un pas de plus !", reference_asset_id=reference.id, reference_text="x"), OWNER))
    assert job.request["provider"] == "piper-speech" and "reference" not in job.request
    assert "reference_asset_id" not in job.request["speech"]
    [line] = done(queue, job)
    assert line.provider == "piper-speech" and piper.calls[-1][2]["text"] == "Pas un pas de plus !"
    # La conception de voix n'a pas de repli : la candidate sera proposée quand le PC sera rallumé.
    with pytest.raises(JobError, match="provider_unavailable"):
        run(queue.submit(speech(text="Bonjour.", voice_design=DESIGN), OWNER))
    # Sans aucun repli configuré : indisponible, la table applique S-4.
    alone = queue_with(store, **{"local-speech": Gpu(up=False).speech()})
    with pytest.raises(JobError, match="provider_unavailable"):
        run(alone.submit(speech(text="Bonjour.", reference_asset_id=reference.id, reference_text="x"), OWNER))


def test_plain_speech_default_is_unchanged(store):
    piper = Piper()
    gpu = Gpu()
    queue = queue_with(store, **{"local-speech": gpu.speech(), "piper-speech": piper.provider()})
    job = run(queue.submit(speech(text="Le narrateur parle."), OWNER))
    assert job.request["provider"] == "piper-speech" and gpu.calls == []


def test_image_default_prefers_local_then_falls_back_to_openrouter(store):
    gpu = Gpu()
    queue = queue_with(store, **{"local-image": gpu.image()})
    portrait = Generation(image={"type": "portrait", "prompt": "grumpy dwarf", "width": 1024, "height": 1024, "seed": 11},
                          provider="default", campaign_ref="campaign/alpha")
    job = run(queue.submit(portrait, OWNER))
    assert job.request["provider"] == "local-image"
    [asset] = done(queue, job)
    assert asset.provider == "local-image" and asset.cost_amount == 0 and gpu.calls[-1][2]["seed"] == 11
    assert run(queue.submit(portrait, OWNER)).id == job.id
    other_seed = portrait.model_copy(update={"image": portrait.image.model_copy(update={"seed": 22})})
    assert run(queue.submit(other_seed, OWNER)).id != job.id
    # Serveur arrêté : modèle OpenRouter gratuit approuvé par l'opérateur, dans les règles de budget existantes.
    registry = ProviderRegistry({"local-image": Gpu(up=False).image(),
                                 image_provider_key("test/one"): OpenRouterImageProvider(model="test/one", api_key="k")},
                                image_models=("test/one",), default_image_model="test/one")
    fallback = JobQueue(store, registry, membership=membership)
    fallback.approved_image_provider = lambda model, verify_free=False: asyncio.sleep(0, registry[image_provider_key(model)])
    job = run(fallback.submit(portrait, OWNER))
    assert job.request["provider"] == image_provider_key("test/one")
    # Rien de configuré en repli : indisponible.
    with pytest.raises(JobError, match="provider_unavailable"):
        run(queue_with(store, **{"local-image": Gpu(up=False).image()}).submit(portrait, OWNER))


def test_clone_fallback_prefers_free_openrouter_in_its_format(store):
    from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
    from rpg_media.providers.registry import speech_provider_key
    from rpg_media.providers.speech import OpenAISpeechProvider
    registry = ProviderRegistry({"local-speech": Gpu(up=False).speech(), "piper-speech": Piper().provider(),
                                 "openai-speech": OpenAISpeechProvider(api_key="sk-test"),
                                 speech_provider_key("free/voice"): OpenRouterSpeechProvider(api_key="k", model="free/voice")},
                                speech_models=("free/voice",), default_speech_model="free/voice")
    queue = JobQueue(store, registry, membership=membership)
    queue.approved_speech_provider = lambda model, verify_free=False: asyncio.sleep(0, registry[speech_provider_key(model)])
    reference = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="r", owner_sub="user/alice",
                             campaign_ref="campaign/alpha", provider="local-speech")
    line = speech(text="Pas un pas de plus !", reference_asset_id=reference.id, reference_text="x")
    # Gratuit d'abord (OpenRouter approuvé, en MP3), le modèle local demandé n'est pas transmis au repli.
    job = run(queue.submit(line.model_copy(update={"model": "qwen3-tts-1.7b-fish-s1-mini"}), OWNER))
    assert job.request["provider"] == speech_provider_key("free/voice") and job.request["speech"]["format"] == "mp3"
    # Sans OpenRouter : Piper (gratuit) passe avant l'option OpenAI payante.
    del registry[speech_provider_key("free/voice")]
    registry.default_speech_model = None
    assert run(queue.submit(line, OWNER)).request["provider"] == "piper-speech"


def test_player_never_clones_even_their_own_voice(store):
    queue = queue_with(store, **{"local-speech": Gpu().speech()})
    player = {**OWNER, "sub": "user/paul", "campaigns": {"campaign/alpha": "player"}}
    own = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="p", owner_sub="user/paul",
                       campaign_ref=None, provider="local-speech")
    with pytest.raises(JobError, match="reference_not_found"):
        run(queue.submit(speech(text="Bonjour.", reference_asset_id=own.id, reference_text="x"), player))
    # Une référence d'une autre campagne ne sert pas ici, même pour un MJ des deux.
    gm = {**OWNER, "campaigns": {"campaign/alpha": "gm", "campaign/beta": "gm"}}
    beta = store.create(wav(), type="voice", mime="audio/wav", request_fingerprint="b", owner_sub="user/alice",
                        campaign_ref="campaign/beta", provider="local-speech")
    with pytest.raises(JobError, match="reference_not_found"):
        run(queue.submit(speech(text="Bonjour.", reference_asset_id=beta.id, reference_text="x"), gm))
