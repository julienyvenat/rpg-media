"""Lot 5 voice: Piper by default, the paid OpenAI option off by default, live sentence synthesis for the table."""
import asyncio
from dataclasses import replace
from decimal import Decimal
import io
import json
import math
from pathlib import Path
import struct
import wave

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest
from sqlmodel import Session, select

from rpg_media.api.app import create_app
from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue, Limits
from rpg_media.core.live_speech import LiveSpeech, LiveSpeechRequest
from rpg_media.core.models import Asset, LiveSpeechSpend
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import ProviderError
from rpg_media.providers.piper_speech import PiperSpeechProvider
from rpg_media.providers.registry import ProviderRegistry, configured_providers
from rpg_media.providers.speech import FakeSpeechProvider, OpenAISpeechProvider, SpeechRequest
from .test_storage import headers, settings  # noqa: F401 (fixture)


def run(coro):
    return asyncio.run(coro)


def wav(frames=2205):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(22050)
        audio.writeframes(b"".join(struct.pack("<h", int(800 * math.sin(n / 7))) for n in range(frames)))
    return output.getvalue()


class Piper:
    """The `piper.http_server` contract: POST /synthesize {text, voice} -> WAV bytes."""
    def __init__(self, status=200, content=None, delay=0):
        self.calls, self.status, self.content, self.delay = [], status, content, delay

    async def __call__(self, request):
        self.calls.append((request.method, request.url.path, json.loads(request.content)))
        if self.delay:
            await asyncio.sleep(self.delay)
        return httpx.Response(self.status, content=wav() if self.content is None else self.content)

    def provider(self, **kwargs):
        return PiperSpeechProvider(url="http://piper:5000", transport=httpx.MockTransport(self), **kwargs)


def identity(role="gm", scope=("media:read", "media:generate")):
    return {"sub": "service/table" if role == "gm" else "user/alice", "token_use": "service" if role == "gm" else "user",
            "campaigns": {"campaign/alpha": role}, "scope": list(scope)}


async def membership(principal, campaign):
    return principal["campaigns"].get(campaign)


@pytest.fixture
def store(tmp_path):
    value = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    yield value
    value.close()


def test_piper_posts_text_and_voice_and_validates_wav():
    piper = Piper()
    provider = piper.provider(voices=("fr_FR-upmc-medium",))
    result = run(provider.generate(SpeechRequest(text="Le dragon s’éveille.", lang="fr", format="wav")))
    assert piper.calls == [("POST", "/synthesize", {"text": "Le dragon s’éveille.", "voice": "fr_FR-siwis-medium"})]
    assert result.mime == "audio/wav" and result.provider == "piper-speech" and result.cost_amount == 0
    # An installed voice is honoured; OpenAI names (the request default "alloy") fall back to the default voice.
    run(provider.generate(SpeechRequest(text="Bonjour.", voice_id="fr_FR-upmc-medium", format="wav")))
    assert piper.calls[-1][2]["voice"] == "fr_FR-upmc-medium"
    assert provider.cost_upper_bound(SpeechRequest(text="x" * 4000, format="wav")) == 0
    with pytest.raises(ProviderError, match="unsupported_format"):
        run(provider.generate(SpeechRequest(text="Bonjour.", format="mp3")))


@pytest.mark.parametrize("status,content,code", [(500, b"boom", "provider_unavailable"), (200, b"<html>no</html>", "invalid_audio"),
                                                 (200, wav()[:-40], "invalid_audio")])
def test_piper_failures_are_opaque(status, content, code):
    with pytest.raises(ProviderError, match=code) as error:
        run(Piper(status, content).provider().generate(SpeechRequest(text="SECRET_LINE", format="wav")))
    assert "SECRET_LINE" not in str(error.value)


def test_piper_bounds_and_configuration():
    with pytest.raises(ProviderError, match="provider_response_too_large"):
        run(Piper().provider(max_bytes=100).generate(SpeechRequest(text="Bonjour.", format="wav")))
    for url in ("ftp://piper", "http://user:pw@piper:5000", "http://piper:5000/x", "http://piper:5000/?a=1", ""):
        with pytest.raises(ProviderError):
            PiperSpeechProvider(url=url)
    with pytest.raises(ProviderError):
        PiperSpeechProvider(url="http://piper:5000", voice="../../etc/passwd")
    unreachable = PiperSpeechProvider(url="http://piper:5000", transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down"))))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        run(unreachable.generate(SpeechRequest(text="Bonjour.", format="wav")))


def test_registry_piper_default_and_paid_openai_opt_in(monkeypatch):
    for name in ("MEDIA_PIPER_URL", "MEDIA_OPENAI_SPEECH_ENABLED", "OPENAI_API_KEY", "MEDIA_LIVE_SPEECH_PROVIDER", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    providers = configured_providers()
    assert providers.live_speech_provider == "piper-speech"
    assert "piper-speech" not in providers and "openai-speech" not in providers
    monkeypatch.setenv("MEDIA_PIPER_URL", "http://piper:5000")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    providers = configured_providers()
    assert isinstance(providers["piper-speech"], PiperSpeechProvider) and providers["piper-speech"].model == "fr_FR-siwis-medium"
    # A key alone never enables the paid voice.
    assert "openai-speech" not in providers
    monkeypatch.setenv("MEDIA_OPENAI_SPEECH_ENABLED", "true")
    assert isinstance(configured_providers()["openai-speech"], OpenAISpeechProvider)
    monkeypatch.setenv("MEDIA_OPENAI_SPEECH_ENABLED", "yes")
    with pytest.raises(ValueError):
        configured_providers()
    monkeypatch.setenv("MEDIA_OPENAI_SPEECH_ENABLED", "false")
    monkeypatch.setenv("MEDIA_LIVE_SPEECH_PROVIDER", "openrouter-speech")
    with pytest.raises(ValueError):
        configured_providers()


def test_speech_job_defaults_to_piper_and_publishes_wav(store):
    piper = Piper()
    queue = JobQueue(store, ProviderRegistry({"piper-speech": piper.provider()}), membership=membership)
    owner = {"sub": "user/alice", "token_use": "user", "campaigns": {"campaign/alpha": "gm"}, "scope": ["media:read", "media:generate"]}
    job = run(queue.submit(Generation(speech={"text": "Bonjour. Au revoir.", "lang": "fr", "format": "wav"},
                                      provider="default", campaign_ref="campaign/alpha"), owner))
    assert job.request["provider"] == "piper-speech" and job.request["model"] == "fr_FR-siwis-medium"
    run(queue.run_one())
    done = queue.get(job.id.removeprefix("job/"), owner)
    assert done.status == "done" and len(piper.calls) == 1
    with Session(store.engine) as session:
        asset = session.get(Asset, done.asset_ids[0])
        assert asset.mime == "audio/wav" and asset.provider == "piper-speech" and asset.cost_amount == 0
    # Without Piper the default keeps the approved OpenRouter list (none here).
    bare = JobQueue(store, ProviderRegistry({"fake-speech": FakeSpeechProvider()}), membership=membership)
    with pytest.raises(JobError, match="provider_unavailable|model_not_approved"):
        run(bare.submit(Generation(speech={"text": "Bonjour.", "format": "wav"}, provider="default", campaign_ref="campaign/alpha"), owner))


def test_paid_openai_job_needs_a_budget(store):
    content = Path(__file__).with_name("fixtures").joinpath("silence.mp3").read_bytes()
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=content)
    openai = OpenAISpeechProvider(api_key="sk-test", transport=httpx.MockTransport(handler))
    owner = {"sub": "user/alice", "token_use": "user", "campaigns": {"campaign/alpha": "gm"}, "scope": ["media:generate"]}
    body = Generation(speech={"text": "Bonjour.", "format": "mp3"}, provider="openai-speech", campaign_ref="campaign/alpha")
    queue = JobQueue(store, ProviderRegistry({"openai-speech": openai}), membership=membership,
                     limits=Limits(Decimal("0"), usd_to_eur=Decimal("0.9")))
    with pytest.raises(JobError, match="budget_exceeded"):
        run(queue.submit(body, owner))
    assert sent == [] and openai.cost_upper_bound(SpeechRequest(text="x" * 1000)) == Decimal("0.015")


def live(store, providers, *, budget="0", timeout=2):
    queue = JobQueue(store, providers, membership=membership, limits=Limits(Decimal(budget), usd_to_eur=Decimal("1")))
    return LiveSpeech(queue, timeout=timeout)


def test_live_speech_piper_sentence_without_job_or_asset(store):
    piper = Piper()
    service = live(store, ProviderRegistry({"piper-speech": piper.provider()}))
    result = run(service.synthesize(LiveSpeechRequest(campaign_ref="campaign/alpha", text="Une ombre passe."), identity()))
    assert result.mime == "audio/wav" and piper.calls[0][2]["text"] == "Une ombre passe."
    with Session(store.engine) as session:
        assert session.exec(select(Asset)).all() == [] and session.exec(select(LiveSpeechSpend)).all() == []


def test_live_speech_refusals(store):
    piper = Piper(delay=0.5)
    service = live(store, ProviderRegistry({"piper-speech": piper.provider()}), timeout=0.1)
    request = LiveSpeechRequest(campaign_ref="campaign/alpha", text="Bonjour.")
    with pytest.raises(ProviderError, match="provider_unavailable"):
        run(service.synthesize(request, identity()))  # slow Piper: the table falls back to the browser voice
    with pytest.raises(JobError, match="forbidden"):
        run(service.synthesize(request, identity(scope=("media:read",))))
    with pytest.raises(JobError, match="forbidden"):
        run(service.synthesize(request.model_copy(update={"campaign_ref": "campaign/other"}), identity()))
    with pytest.raises(JobError, match="provider_unavailable"):
        run(live(store, ProviderRegistry({})).synthesize(request, identity()))
    with pytest.raises(JobError, match="provider_unavailable"):
        run(service.synthesize(request.model_copy(update={"provider": "openai-speech"}), identity()))
    with pytest.raises(ValueError):
        LiveSpeechRequest(campaign_ref="campaign/alpha", text="x" * 1001)


def test_live_openai_reserves_against_the_shared_budget(store):
    content = Path(__file__).with_name("fixtures").joinpath("silence.mp3").read_bytes()
    sent = []
    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=content)
    providers = ProviderRegistry({"openai-speech": OpenAISpeechProvider(api_key="sk-test", transport=httpx.MockTransport(handler))},
                                 live_speech_provider="openai-speech")
    request = LiveSpeechRequest(campaign_ref="campaign/alpha", text="x" * 1000)
    with pytest.raises(JobError, match="budget_exceeded"):
        run(live(store, providers).synthesize(request, identity()))  # default budget 0 €: never billed
    assert sent == []
    service = live(store, providers, budget="0.02")
    assert run(service.synthesize(request, identity())).mime == "audio/mpeg"
    assert sent[0]["response_format"] == "mp3"
    with Session(store.engine) as session:
        spend = session.exec(select(LiveSpeechSpend)).one()
        assert spend.estimated_eur_micros == 15000 and spend.characters == 1000 and not hasattr(spend, "text")
    with pytest.raises(JobError, match="budget_exceeded"):
        run(service.synthesize(request, identity()))  # 0.015 + 0.015 > 0.02
    assert len(sent) == 1


def test_live_speech_route(settings, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))
    piper = Piper()
    app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=path),
                     providers=ProviderRegistry({"piper-speech": piper.provider()}), membership=membership, run_worker=False)
    with TestClient(app) as client:
        body = {"campaign_ref": "campaign/alpha", "text": "Bienvenue à la table.", "lang": "fr"}
        response = client.post("/api/v1/speech/live", json=body, headers=headers(key, role="gm", scope="media:generate"))
        assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
        assert response.headers["cache-control"] == "no-store" and response.content.startswith(b"RIFF")
        # Le vrai appelant : l'identité de service de la table (MJ de la campagne), pour la voix lue sur la télé.
        table = headers(key, sub="service/table", role="gm", scope="media:generate", token_use="service", roles=["service"])
        spoken = client.post("/api/v1/speech/live", json=body, headers=table)
        assert spoken.status_code == 200 and spoken.content.startswith(b"RIFF"), spoken.text
        assert client.post("/api/v1/speech/live", json=body, headers=headers(key, role="gm")).status_code == 403
        assert client.post("/api/v1/speech/live", json=body | {"extra": 1}, headers=headers(key, role="gm", scope="media:generate")).status_code == 422
        piper.status = 503
        failed = client.post("/api/v1/speech/live", json=body, headers=headers(key, role="gm", scope="media:generate"))
        assert failed.status_code == 503 and "Bienvenue" not in failed.text


@pytest.mark.skipif(not __import__("os").environ.get("MEDIA_TEST_PIPER_URL"), reason="real Piper server absent (MEDIA_TEST_PIPER_URL)")
def test_real_piper_siwis_sentence():
    import os, time
    provider = PiperSpeechProvider(url=os.environ["MEDIA_TEST_PIPER_URL"])
    start = time.monotonic()
    result = run(provider.generate(SpeechRequest(text="La porte de la crypte grince lentement.", lang="fr", format="wav")))
    elapsed = time.monotonic() - start
    from rpg_media.providers.speech import validate_audio
    duration = validate_audio(result.content, result.mime)
    assert result.model == "fr_FR-siwis-medium" and duration > 1 and elapsed < duration  # faster than real time
