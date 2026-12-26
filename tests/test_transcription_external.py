"""Saisie vocale, lot 3 (CDC Saisie vocale avec Whisper, SV-5, SV-11) : carte saturée ou PC absent → transcription de
secours par OpenRouter, avec la clé du joueur qui parle et sous ses plafonds (hub), seulement s'il a accepté que son audio
parte à l'extérieur ; sans accord, aucun octet ne sort. Fournisseur et coût tracés, jamais l'audio ni le texte."""
import asyncio
import base64
from decimal import Decimal
import json
import logging

from cryptography.fernet import Fernet
import httpx
import pytest

from rpg_media.core.jobs import JobError
from rpg_media.core.membership import HubMembership
from rpg_media.core.observability import JOURNAL
from rpg_media.providers.images import ProviderError
from rpg_media.providers.registry import external_transcriber_from_env
from rpg_media.providers.transcription import FakeTranscriber, LocalTranscriber, OpenRouterTranscriber
from .test_storage import settings  # noqa: F401 (fixture)
from .test_transcription import MARKER, media, request_body, speech, table  # noqa: F401 (fixture)

PLAYER_KEY = "sk-or-v1-SECRET-player-key-Tz42"  # gitleaks:allow
BUSY = httpx.MockTransport(lambda request: httpx.Response(503, json={"detail": "saturated"}))


class Hub:
    """Le hub vu de rpg-media : appartenance, puis réservation sous les plafonds du joueur et rapprochement."""

    def __init__(self, cipher, *, refuse=None):
        self.cipher, self.refuse, self.reserved, self.settled = cipher, refuse, [], []

    async def __call__(self, principal, campaign):
        roles = {"service/table": "gm", "user/alice": "player"} if campaign == "campaign/alpha" else {}
        return roles.get(principal["sub"])

    async def transcription_key(self, player_sub, campaign_ref, model, estimate_usd):
        self.reserved.append((player_sub, campaign_ref, model, estimate_usd))
        if self.refuse:
            raise JobError(self.refuse)
        return self.cipher.encrypt(PLAYER_KEY.encode()).decode(), "provider-use/1"

    async def settle_transcription(self, reservation, cost_usd):
        self.settled.append((reservation, cost_usd))


class OpenRouter:
    def __init__(self, status=200, body=None):
        self.requests, self.status = [], status
        self.body = body if body is not None else {"text": "Je demande à Brann la route.",
                                                   "usage": {"cost": 0.00042, "seconds": 2.1}}

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def fallback(media):
    build, key, _ = media
    cipher = Fernet(Fernet.generate_key())

    def start(local=None, *, refuse=None, status=200, body=None, **kwargs):
        hub, openrouter = Hub(cipher, refuse=refuse), OpenRouter(status, body)
        external = OpenRouterTranscriber(model="openai/whisper-large-v3-turbo", transport=httpx.MockTransport(openrouter))
        client = build(LocalTranscriber(url="http://gpu:8090", transport=BUSY) if local is None else local,
                       membership=hub, external_transcriber=external, **kwargs)
        client.app.state.transcription.queue.cipher = cipher
        return client, hub, openrouter

    return start, key


def code(response):
    return response.json()["error"]["details"][0]["code"]


def test_busy_card_with_consent_goes_to_the_players_key_and_traces_provider_and_cost(fallback, caplog):
    start, key = fallback
    client, hub, openrouter = start()
    with caplog.at_level(logging.INFO), client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 200, response.text
    assert response.json() == {"text": "Je demande à Brann la route.", "lang": "fr",
                               "provider": "openrouter-transcription", "model": "openai/whisper-large-v3-turbo",
                               "external": True}
    # Clé du joueur qui parle, réservée sous ses plafonds avant l'envoi, puis rapprochée au coût renvoyé.
    assert hub.reserved == [("user/alice", "campaign/alpha", "openai/whisper-large-v3-turbo", Decimal("0.01"))]
    assert hub.settled == [("provider-use/1", Decimal("0.00042"))]
    (sent,) = openrouter.requests
    assert str(sent.url) == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert sent.headers["authorization"] == "Bearer " + PLAYER_KEY
    payload = json.loads(sent.content)
    assert payload["model"] == "openai/whisper-large-v3-turbo" and payload["language"] == "fr"
    assert base64.b64decode(payload["input_audio"]["data"]) == speech() and payload["input_audio"]["format"] == "wav"
    assert "Brann" in payload["prompt"] and "Ysolde" in payload["prompt"]  # noms connus du joueur seulement (SV-8)
    # Fournisseur et coût tracés ; ni audio, ni texte, ni vocabulaire, ni clé dans les journaux.
    logs = caplog.text + JOURNAL.read(0, 5000)
    assert "openrouter-transcription" in JOURNAL.read(0, 5000) and "0.00042" in JOURNAL.read(0, 5000)
    for secret in (MARKER.decode(), PLAYER_KEY, "Brann", "la route", payload["input_audio"]["data"][:64]):
        assert secret not in logs


def test_without_consent_not_a_byte_leaves(fallback):
    start, key = fallback
    client, hub, openrouter = start()
    with client:
        for body in (request_body(), request_body(external_consent=False)):
            response = client.post("/api/v1/transcriptions", json=body, headers=table(key))
            assert response.status_code == 503 and code(response) == "transcription_saturated"
    assert openrouter.requests == [] and hub.reserved == []


def test_no_card_configured_goes_to_the_fallback_too(fallback):
    start, key = fallback
    client, hub, openrouter = start(False)  # aucun PC configuré : `transcription_unavailable`, secours aussi (SV-11)
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 200 and response.json()["external"] is True and len(openrouter.requests) == 1


def test_consent_is_never_used_when_the_card_answers(fallback):
    from gpu_worker.app import create_app as create_worker
    from .test_transcription import Transcribing
    start, key = fallback
    local = LocalTranscriber(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_worker(Transcribing())))
    client, hub, openrouter = start(local)
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 200 and response.json()["external"] is False
    assert openrouter.requests == [] and hub.reserved == []


@pytest.mark.parametrize("refuse", ["external_key_missing", "external_cap_reached", "external_unavailable"])
def test_no_key_or_cap_reached_falls_back_to_the_browser(fallback, refuse):
    """Pas de clé, clé pas choisie pour ses médias, plafond atteint, pas de séance : 503, la table bascule sur le
    navigateur ; rien n'est envoyé ni décompté du quota."""
    start, key = fallback
    client, hub, openrouter = start(refuse=refuse, transcription_per_minute=1)
    with client:
        for _ in range(2):
            response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
            assert response.status_code == 503 and code(response) == refuse
    assert openrouter.requests == [] and len(hub.reserved) == 2


@pytest.mark.parametrize("status,body,billed", [(402, {"error": {"message": "Insufficient credits"}}, False),
                                                (401, {}, False), (400, {}, False), (429, {}, True), (502, {}, True),
                                                (200, {"usage": {"cost": 0.1}}, True), (200, {"text": 3}, True)])
def test_provider_failure_falls_back_and_frees_what_was_not_billed(fallback, status, body, billed):
    """Échec d'OpenRouter après l'envoi : 503. Refus sûr sans facture (clé refusée, crédit épuisé, requête invalide) :
    réservation remise à zéro et quota rendu ; sinon (limite, 5xx, réponse invalide) l'estimation reste comptée."""
    start, key = fallback
    client, hub, openrouter = start(status=status, body=body, transcription_per_minute=1)
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
        again = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 503 and code(response) == "external_unavailable"
    assert again.status_code == 429  # envoyée : la phrase compte, même refusée (pas d'appels illimités)
    assert hub.settled == ([] if billed else [("provider-use/1", Decimal("0"))])


def test_a_reservation_that_never_left_is_freed(fallback):
    start, key = fallback
    client, hub, openrouter = start()
    client.app.state.transcription.queue.cipher = Fernet(Fernet.generate_key())  # clé maître différente : indéchiffrable
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 503 and openrouter.requests == []
    assert hub.settled == [("provider-use/1", Decimal("0"))]


def test_a_slow_cost_confirmation_never_loses_a_paid_sentence(fallback):
    """La phrase est déjà payée quand le hub confirme le coût : une confirmation lente ne la change jamais en 503."""
    start, key = fallback
    client, hub, openrouter = start()
    client.app.state.transcription.external.timeout = 0.2  # délai du secours : 0,2 s d'appel + 5 s pour le hub
    reserve, settle = hub.transcription_key, hub.settle_transcription

    async def slow_reserve(*args):
        await asyncio.sleep(0.4)
        return await reserve(*args)

    async def slow_settle(*args):
        await asyncio.sleep(30)  # coupé par la confirmation elle-même (5 s), pas par le délai du secours
        return await settle(*args)

    hub.transcription_key, hub.settle_transcription = slow_reserve, slow_settle
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 200, response.text
    assert response.json()["text"] == "Je demande à Brann la route." and len(openrouter.requests) == 1


def test_never_more_than_30_seconds_leave(fallback):
    """Le PC mesure la durée au décodage ; avant l'extérieur, l'en-tête WAV ou une borne de taille la garantit."""
    import io
    import wave
    start, key = fallback
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * 8000 * 31)
    client, hub, openrouter = start()
    with client:
        forged = bytearray(output.getvalue())
        forged[28:32] = (10 ** 9).to_bytes(4, "little")  # champ « débit » falsifié : ignoré
        for audio in (output.getvalue(), bytes(forged), b"OggS\x00" + b"\x00" * (481 * 1024)):
            response = client.post("/api/v1/transcriptions", json=request_body(audio=audio, external_consent=True),
                                   headers=table(key))
            assert response.status_code == 422 and code(response) == "audio_too_long"
    assert openrouter.requests == [] and hub.reserved == []


def test_consent_never_opens_the_fallback_before_the_checks(fallback):
    """Accord donné, mais appelant, audio ou hub refusés : ni réservation ni requête vers OpenRouter."""
    from .test_storage import headers
    start, key = fallback
    client, hub, openrouter = start()

    async def hub_down(principal, campaign):
        raise JobError("hub_unavailable")

    with client:
        for body, auth in ((request_body(external_consent=True),
                            headers(key, sub="user/alice", role="player", scope="media:generate")),
                           (request_body(audio=b"\x00" + MARKER, external_consent=True), table(key))):
            assert client.post("/api/v1/transcriptions", json=body, headers=auth).status_code in (403, 422)
        client.app.state.transcription.queue.membership = hub_down
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
        assert response.status_code == 503 and code(response) == "hub_unavailable"
    assert openrouter.requests == [] and hub.reserved == []


def test_unknown_cost_keeps_the_estimate(fallback):
    start, key = fallback
    client, hub, _ = start(body={"text": "Bonjour."})
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert response.status_code == 200 and hub.settled == []


def test_a_non_member_never_reaches_the_fallback(fallback):
    start, key = fallback
    client, hub, openrouter = start()
    with client:
        response = client.post("/api/v1/transcriptions", json=request_body(player_sub="user/mallory", external_consent=True),
                               headers=table(key))
    assert response.status_code == 403 and openrouter.requests == [] and hub.reserved == []


def test_external_audio_is_never_kept(fallback, tmp_path, monkeypatch, caplog):
    import tempfile
    start, key = fallback
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    client, _, _ = start()
    with caplog.at_level(logging.DEBUG), client:
        assert client.post("/api/v1/transcriptions", json=request_body(external_consent=True),
                           headers=table(key)).status_code == 200
    encoded = base64.b64encode(speech())
    for path in tmp_path.rglob("*"):
        if path.is_file() and path.name != "public.json":
            assert MARKER not in path.read_bytes() and encoded[:64] not in path.read_bytes(), path
    assert MARKER.decode() not in caplog.text and PLAYER_KEY not in caplog.text


@pytest.mark.parametrize("audio,expected", [(speech(), "wav"), (b"OggS\x00" + b"\x00" * 16, "ogg"),
                                            (b"\x1aE\xdf\xa3\x01" + b"\x00" * 16, "webm"),
                                            (b"\x00\x00\x00\x1cftypM4A " + b"\x00" * 16, "m4a")])
def test_openrouter_receives_the_browser_format(audio, expected):
    sent = []

    def answer(request):
        sent.append(json.loads(request.content)["input_audio"]["format"])
        return httpx.Response(200, json={"text": "ok", "usage": {"cost": "0.0001"}})

    provider = OpenRouterTranscriber(model="openai/whisper-large-v3-turbo", transport=httpx.MockTransport(answer))
    result = asyncio.run(provider.transcribe(audio, "en", [], api_key=PLAYER_KEY))
    assert sent == [expected] and result.external is True and result.cost_usd == Decimal("0.0001")


def test_slow_provider_is_cut(monkeypatch):
    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"text": "trop tard"})

    provider = OpenRouterTranscriber(model="openai/whisper-large-v3-turbo", transport=httpx.MockTransport(slow),
                                     timeout=0.2)
    with pytest.raises(ProviderError, match="external_unavailable"):
        asyncio.run(provider.transcribe(speech(), "fr", [], api_key=PLAYER_KEY))


def test_hub_reservation_codes(monkeypatch):
    calls = []

    def hub(request):
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path.endswith("/usage"):
            return httpx.Response(200, json={"ok": True})
        status, detail = {"user/none": (404, "not_found"), "user/cap": (409, "provider_month_cap"),
                          "user/closed": (403, "forbidden")}.get(body["user_id"], (200, None))
        if status != 200:
            return httpx.Response(status, json={"error": {"code": detail, "details": [{"code": detail}]}})
        return httpx.Response(200, json={"ciphertext": "c1", "reservation": "provider-use/9"})

    membership = HubMembership("https://hub.test", transport=httpx.MockTransport(hub))
    monkeypatch.setattr(membership, "_token", lambda: "service-token")
    assert asyncio.run(membership.transcription_key("user/alice", "campaign/a", "m", Decimal("0.01"))) == (
        "c1", "provider-use/9")
    assert calls[0][1] == {"user_id": "user/alice", "kind": "openrouter", "purpose": "transcription",
                           "campaign_id": "campaign/a", "model": "m", "estimate_usd": 0.01}
    for user, expected in (("user/none", "external_key_missing"), ("user/cap", "external_cap_reached"),
                           ("user/closed", "external_unavailable")):
        with pytest.raises(JobError, match=expected):
            asyncio.run(membership.transcription_key(user, "campaign/a", "m", Decimal("0.01")))
    asyncio.run(membership.settle_transcription("provider-use/9", Decimal("0.00042")))
    assert calls[-1] == ("/api/v1/ai-providers/usage", {"reservation": "provider-use/9", "input_tokens": 0,
                                                       "output_tokens": 0, "cost_usd": 0.00042})


def test_external_transcriber_from_env(monkeypatch):
    for name in ("MEDIA_TRANSCRIPTION_EXTERNAL", "MEDIA_TRANSCRIPTION_EXTERNAL_MODEL"):
        monkeypatch.delenv(name, raising=False)
    default = external_transcriber_from_env()
    assert isinstance(default, OpenRouterTranscriber) and default.model == "openai/whisper-large-v3-turbo"
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_EXTERNAL_MODEL", "openai/whisper-1")
    assert external_transcriber_from_env().model == "openai/whisper-1"
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_EXTERNAL", "fake")
    assert isinstance(external_transcriber_from_env(), FakeTranscriber)
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_EXTERNAL", "off")
    assert external_transcriber_from_env() is None
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_EXTERNAL", "maybe")
    with pytest.raises(ValueError):
        external_transcriber_from_env()


def test_fakes_for_the_table_and_the_recette(media, monkeypatch):
    """Démo sans PC ni clé : `MEDIA_TRANSCRIPTION_PROVIDER=fake-saturated` (carte toujours occupée) et
    `MEDIA_TRANSCRIPTION_EXTERNAL=fake` (secours simulé, sans hub ni clé) ; l'accord reste exigé."""
    from rpg_media.providers.registry import transcriber_from_env
    build, key, _ = media
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_PROVIDER", "fake-saturated")
    monkeypatch.setenv("MEDIA_TRANSCRIPTION_EXTERNAL", "fake")
    with build(transcriber_from_env(), external_transcriber=external_transcriber_from_env()) as client:
        refused = client.post("/api/v1/transcriptions", json=request_body(), headers=table(key))
        sent = client.post("/api/v1/transcriptions", json=request_body(external_consent=True), headers=table(key))
    assert refused.status_code == 503 and code(refused) == "transcription_saturated"
    assert sent.status_code == 200 and sent.json() == {"text": "Je m'approche et je parle à Brann.", "lang": "fr",
                                                       "provider": "fake-external-transcription", "model": "fake",
                                                       "external": True}
