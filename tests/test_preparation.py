"""Préparation du scénario (CDC Préparation, lot 2) : médias rattachés à l'univers, hors campagne, et banques de sons."""
import asyncio
from dataclasses import replace
import json
import time
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from rpg_media.api.app import create_app
from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import FakeImageProvider, ProviderError
from rpg_media.providers.registry import configured_providers
from rpg_media.providers.sound_banks import (CatalogSoundBank, FakeSoundBank, FreesoundBank, SoundBanks, SoundRequest,
                                             license_name, tone)
from rpg_media.providers.speech import FakeSpeechProvider
from .test_storage import headers

UNIVERSE = "codex:universe/brumes"
PREPARE = ["media:read", "media:generate", "media:prepare"]


def preparer(sub="service/gm-agents", scope=PREPARE):
    return {"sub": sub, "token_use": "service", "scope": list(scope), "campaigns": {}}


async def membership(identity, campaign):
    return identity["campaigns"].get(campaign) if campaign else "active"


@pytest.fixture
def queue(tmp_path):
    store = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    providers = {"fake-image": FakeImageProvider(), "fake-speech": FakeSpeechProvider(),
                 "fake-sound-bank": FakeSoundBank()}
    result = JobQueue(store, providers, membership=membership)
    yield result
    store.close()


def run(coro):
    return asyncio.run(coro)


def sound(query="grotte humide", **changes):
    return Generation(**{"sound": {"query": query, "lang": "fr"}, "provider": "fake-sound-bank", "universe_ref": UNIVERSE,
                         **changes})


def finished(queue, job, who):
    run(queue.run_one())
    return queue.get(job.id.removeprefix("job/"), who)


def test_cave_ambiance_comes_from_a_bank_with_source_and_license(queue):
    """§13 : une ambiance « grotte » vient d'une banque, avec source et licence enregistrées."""
    job = run(queue.submit(sound(), preparer()))
    done = finished(queue, job, preparer())
    assert done.status == "done" and len(done.asset_ids) == 1
    asset = queue.store.get(done.asset_ids[0].removeprefix("asset/"), preparer("service/codex", ["media:read", "media:prepare"]))
    assert asset.type == "music" and asset.campaign_ref is None and asset.universe_ref == UNIVERSE
    assert asset.provider == "fake-sound-bank" and asset.cost_amount == 0
    assert asset.provenance == {"source_ref": "https://sounds.invalid/cave", "source": "Fake sound bank", "license": "CC0-1.0",
                                "attribution": {"en": "Cave drips (fixture)", "fr": "Cave drips (fixture)"}}
    assert asset.generation_parameters["bank"] == {"name": "fake-sound-bank", "source": "Fake sound bank", "id": "cave",
                                                   "title": "Cave drips", "url": "https://sounds.invalid/cave"}
    assert asset.generation_parameters["preparation"] is True
    # Même requête : même job, même son (cache par empreinte), aucune nouvelle recherche.
    assert run(queue.submit(sound(), preparer())).id == job.id


def test_no_bank_match_fails_without_blocking(queue):
    job = run(queue.submit(sound("chorale de baleines"), preparer()))
    done = finished(queue, job, preparer())
    assert done.status == "failed" and done.error_code == "sound_not_found" and done.asset_ids == []


def test_preparation_images_and_voices_are_universe_level(queue):
    image = run(queue.submit(Generation(image={"type": "scene", "prompt": "A lighthouse in the fog", "width": 64, "height": 64},
                                        provider="fake-image", universe_ref=UNIVERSE), preparer()))
    voice = run(queue.submit(Generation(speech={"text": "La brume se lève.", "lang": "fr", "format": "wav"},
                                        provider="fake-speech", universe_ref=UNIVERSE), preparer()))
    for job in (image, voice):
        done = finished(queue, job, preparer())
        assert done.status == "done"
        asset = queue.store.get(done.asset_ids[0].removeprefix("asset/"), preparer())
        assert asset.campaign_ref is None and asset.generation_parameters["preparation"] is True


def test_preparation_authority_is_service_only_and_needs_a_universe(queue):
    with pytest.raises(JobError) as error:
        run(queue.submit(sound(universe_ref=None), preparer()))
    assert error.value.code == "universe_required"
    # A service without media:prepare still needs a campaign where it is GM.
    with pytest.raises(JobError) as error:
        run(queue.submit(sound(), preparer(scope=["media:read", "media:generate"])))
    assert error.value.code == "forbidden"
    # A human never gets the preparation authority, even with the scope.
    human = {"sub": "user/alice", "token_use": "user", "scope": PREPARE, "campaigns": {}}
    job = run(queue.submit(sound(), human))
    finished(queue, job, human)
    done = queue.get(job.id.removeprefix("job/"), human)
    assert queue.store.get(done.asset_ids[0].removeprefix("asset/"), human).generation_parameters.get("preparation") is None


def test_preparation_assets_are_never_readable_by_players_or_campaign_services(queue):
    job = run(queue.submit(sound(), preparer()))
    ident = finished(queue, job, preparer()).asset_ids[0].removeprefix("asset/")
    readers = [{"sub": "user/alice", "token_use": "user", "scope": ["media:read"], "campaigns": {"campaign/a": "gm"}},
               {"sub": "service/table", "token_use": "service", "scope": ["media:read"], "campaigns": {"campaign/a": "gm"}}]
    for reader in readers:
        assert queue.store.get(ident, reader) is None
    assert queue.get(job.id.removeprefix("job/"), preparer("service/codex")) is None  # a job is read by its owner only


def test_worker_refuses_a_deactivated_preparer(queue):
    job = run(queue.submit(sound(), preparer()))

    async def gone(identity, campaign):
        return None
    queue.membership = gone
    done = finished(queue, job, preparer())
    assert done.status == "failed" and done.error_code == "forbidden"


def test_catalog_bank_matches_tags_and_keeps_license(tmp_path):
    (tmp_path / "grotte.wav").write_bytes(tone("cave"))
    (tmp_path / "taverne.wav").write_bytes(tone("tavern"))
    (tmp_path / "catalog.json").write_text(json.dumps([
        {"file": "taverne.wav", "tags": ["taverne", "tavern"], "title": "Taverne animée", "source": "BigSoundBank",
         "license": "BigSoundBank (libre de droits)", "attribution": "Joseph Sardin, BigSoundBank.com",
         "url": "https://bigsoundbank.com/sound-0001.html"},
        {"file": "grotte.wav", "tags": ["grotte", "cave", "gouttes"], "title": "Grotte, gouttes d'eau",
         "source": "BigSoundBank", "license": "BigSoundBank (libre de droits)",
         "attribution": "Joseph Sardin, BigSoundBank.com"}]))
    bank = CatalogSoundBank(tmp_path)
    result = run(bank.find(SoundRequest(query="Grotte, écho")))
    assert result.title == "Grotte, gouttes d'eau" and result.source == "BigSoundBank" and result.mime == "audio/wav"
    with pytest.raises(ProviderError) as error:
        run(bank.find(SoundRequest(query="orage")))
    assert error.value.code == "sound_not_found"


@pytest.mark.parametrize("entry", [{"file": "../secret.wav"}, {"file": "sub/x.wav"}, {"file": "x.ogg"},
                                   {"url": "http://insecure.example/x"}])
def test_catalog_refuses_paths_outside_and_bad_entries(tmp_path, entry):
    base = {"file": "x.wav", "tags": ["x"], "title": "x", "source": "s", "license": "l", "attribution": "a"}
    (tmp_path / "catalog.json").write_text(json.dumps([{**base, **entry}]))
    with pytest.raises(ProviderError):
        CatalogSoundBank(tmp_path)


def freesound_transport(calls, *, results=None, status=200):
    def handler(request):
        calls.append(request)
        if request.url.host == "freesound.org":
            return httpx.Response(status, json={"results": results if results is not None else [
                {"id": 1, "name": "bad host", "username": "x", "license": "http://creativecommons.org/publicdomain/zero/1.0/",
                 "url": "https://freesound.org/s/1/", "previews": {"preview-hq-mp3": "https://evil.example/1.mp3"}},
                {"id": 42, "name": "Cave water drops", "username": "alice",
                 "license": "https://creativecommons.org/licenses/by/4.0/", "url": "https://freesound.org/s/42/",
                 "previews": {"preview-hq-mp3": "https://cdn.freesound.org/previews/0/42-hq.mp3"}}]})
        return httpx.Response(200, content=b"ID3fake-mp3")
    return httpx.MockTransport(handler)


def test_freesound_searches_with_header_key_and_records_license():
    calls = []
    bank = FreesoundBank(api_key="SECRET-KEY", transport=freesound_transport(calls))
    result = run(bank.find(SoundRequest(query="cave drops")))
    assert result.license == "CC-BY-4.0" and result.url == "https://freesound.org/s/42/" and result.source == "Freesound"
    assert result.attribution == "« Cave water drops » par alice (Freesound)" and result.content == b"ID3fake-mp3"
    search, download = calls
    assert "SECRET-KEY" not in str(search.url) and search.headers["Authorization"] == "Token SECRET-KEY"
    assert download.url.host == "cdn.freesound.org" and "Authorization" not in download.headers


def test_freesound_errors_never_leak_the_key():
    for status, code in ((401, "provider_unauthorized"), (429, "provider_rate_limited"), (500, "provider_unavailable")):
        bank = FreesoundBank(api_key="SECRET-KEY", transport=freesound_transport([], status=status))
        with pytest.raises(ProviderError) as error:
            run(bank.find(SoundRequest(query="cave")))
        assert error.value.code == code and "SECRET-KEY" not in str(error.value)
    empty = FreesoundBank(api_key="k", transport=freesound_transport([], results=[]))
    with pytest.raises(ProviderError) as error:
        run(empty.find(SoundRequest(query="cave")))
    assert error.value.code == "sound_not_found"


def test_sound_banks_try_each_bank_in_order():
    class Down(FakeSoundBank):
        name = "down"

        async def find(self, request):
            raise ProviderError("provider_unavailable")
    assert run(SoundBanks([Down(), FakeSoundBank()]).find(SoundRequest(query="orage"))).provider == "fake-sound-bank"
    with pytest.raises(ProviderError) as error:
        run(SoundBanks([FakeSoundBank(), Down()]).find(SoundRequest(query="baleine")))
    assert error.value.code == "provider_unavailable"
    assert license_name("http://creativecommons.org/publicdomain/zero/1.0/") == "CC0-1.0"


def test_registry_configures_banks_from_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("FREESOUND_API_KEY", raising=False)
    monkeypatch.delenv("MEDIA_SOUND_CATALOG_DIR", raising=False)
    providers = configured_providers()
    assert isinstance(providers["fake-sound-bank"], FakeSoundBank) and "sound-banks" not in providers
    (tmp_path / "catalog.json").write_text("[]")
    monkeypatch.setenv("MEDIA_SOUND_CATALOG_DIR", str(tmp_path))
    monkeypatch.setenv("FREESOUND_API_KEY", "k")
    assert [bank.name for bank in configured_providers()["sound-banks"].banks] == ["catalog", "freesound"]


# ---------- REST / MCP ----------

@pytest.fixture
def rest(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))
    settings = Settings(tmp_path / "data", "sqlite:///" + str(tmp_path / "data" / "media.sqlite"), development=True,
                        issuer="urn:rpg:dev:local", jwks_file=path)
    providers = {"fake-image": FakeImageProvider(), "fake-speech": FakeSpeechProvider(), "fake-sound-bank": FakeSoundBank()}
    app = create_app(settings, providers=providers, membership=membership, run_worker=False)
    with TestClient(app) as client:
        yield client, key


def service(key, sub="service/gm-agents", scope=PREPARE):
    now = int(time.time())
    claims = {"iss": "urn:rpg:dev:local", "aud": "rpg-media", "sub": sub, "roles": ["service"], "token_use": "service",
              "campaigns": {}, "scope": list(scope), "jti": str(uuid4()), "iat": now, "nbf": now, "exp": now + 300}
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key", "typ": "at+jwt"})
    return {"Authorization": "Bearer " + token}


def test_rest_sound_job_then_codex_reads_the_file(rest):
    client, key = rest
    body = {"sound": {"query": "grotte", "lang": "fr"}, "provider": "fake-sound-bank", "universe_ref": UNIVERSE}
    response = client.post("/api/v1/sounds", json=body, headers=service(key))
    assert response.status_code == 202
    asyncio.run(client.app.state.queue.run_one())
    job = client.get(response.headers["location"], headers=service(key)).json()
    assert job["status"] == "done"
    ident = job["asset_ids"][0].removeprefix("asset/")
    codex = service(key, "service/codex", ["media:read", "media:prepare"])
    view = client.get(f"/api/v1/assets/{ident}", headers=codex).json()
    assert view["provenance"]["license"] == "CC0-1.0" and view["provenance"]["source"] == "Fake sound bank"
    assert view["type"] == "music"
    assert client.get(f"/api/v1/assets/{ident}/file", headers=codex).content.startswith(b"RIFF")
    gm = headers(key, sub="user/gm", role="gm")
    assert client.get(f"/api/v1/assets/{ident}", headers=gm).status_code == 404
    assert client.post("/api/v1/sounds", json={**body, "universe_ref": None}, headers=service(key)).status_code == 422


def test_mcp_generate_sound(rest):
    from .test_mcp import tool
    client, key = rest
    body = {"sound": {"query": "orage"}, "provider": "fake-sound-bank", "universe_ref": UNIVERSE}
    result = tool(client, "generate_sound", {"body": body}, service(key))
    assert not result.get("isError", False), result
    assert result["structuredContent"] == client.post("/api/v1/sounds", json=body, headers=service(key)).json()


def upload(client, auth, *, kind="scene", content=None, mime="image/png", operation=None, title="Phare corrigé"):
    from PIL import Image
    import io
    if content is None:
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "blue").save(buffer, format="PNG")
        content = buffer.getvalue()
    params = {"universe_ref": UNIVERSE, "kind": kind, "title": title, "operation_id": operation or str(uuid4())}
    return client.post("/api/v1/preparation-assets", params=params, content=content,
                       headers={**auth, "Content-Type": mime})


def test_creator_replacement_upload_is_a_preparation_asset(rest):
    client, key = rest
    codex = service(key, "service/codex", ["media:read", "media:prepare"])
    operation = str(uuid4())
    first = upload(client, codex, operation=operation)
    assert first.status_code == 201
    ref = first.json()["asset_ref"]
    assert upload(client, codex, operation=operation).json()["asset_ref"] == ref  # idempotent
    ident = ref.removeprefix("media:asset/")
    view = client.get(f"/api/v1/assets/{ident}", headers=codex).json()
    assert view["campaign_ref"] is None and view["provider"] == "upload" and view["type"] == "scene"
    assert view["provenance"]["license"] == "User-provided"
    assert client.get(f"/api/v1/assets/{ident}", headers=headers(key, role="gm")).status_code == 404
    wav = tone("voice")
    assert upload(client, codex, kind="voice", content=wav, mime="audio/wav").status_code == 201
    assert upload(client, codex, kind="voice", content=b"not audio", mime="audio/wav").status_code == 422
    for auth in (headers(key, scope="media:prepare"), service(key, scope=["media:read", "media:generate"])):
        assert upload(client, auth).status_code == 403
