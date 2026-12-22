"""CDC Musique générée en local, lot 1 : fournisseur local, génération par lot en dernière priorité, jamais pendant une
partie, boucles vérifiées, erreurs propres quand le PC de calcul manque."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from rpg_media.config import Settings
from rpg_media.core.game_activity import GameActivity
from rpg_media.core.jobs import Generation, JobError, JobQueue
from rpg_media.core.models import Asset, Job
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import FakeImageProvider, ProviderError
from rpg_media.providers.local_gpu import LocalMusicProvider
from rpg_media.providers.music import FakeMusicProvider, MusicRequest
from rpg_media.providers.registry import configured_providers
from rpg_media.providers.speech import FakeSpeechProvider, validate_audio
from sqlmodel import Session, select
from .test_piper_speech import wav
from .test_preparation import UNIVERSE, membership, preparer

SCENE = "codex:scene/phare-nuit"


def run(coro):
    return asyncio.run(coro)


class Activity:
    """Faux contrôle « partie en cours » : `free` dit si la carte peut servir à la musique."""
    def __init__(self, free=True):
        self.value, self.calls = free, 0

    async def free(self):
        self.calls += 1
        return self.value


class Gpu:
    """Serveur GPU simulé : /health, puis /music rend une boucle WAV et ses mesures (ou 409 loop_not_found)."""
    def __init__(self, up=True, loop=True):
        self.up, self.loop, self.calls = up, loop, []

    def __call__(self, request):
        if not self.up:
            raise httpx.ConnectError("down")
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(request.content)
        self.calls.append(body)
        if not self.loop:
            return httpx.Response(409, json={"detail": "loop_not_found"})
        return httpx.Response(200, content=wav(), headers={
            "content-type": "audio/wav", "x-music-seed": str(body["seed"] + 1), "x-loop-seconds": "151.5",
            "x-loop-start": "0.4", "x-loop-cut": "151.9", "x-loop-jump-db": "1.2", "x-loop-similarity": "0.93"})

    def provider(self):
        return LocalMusicProvider(url="http://gpu:8090", transport=httpx.MockTransport(self))


def music(**changes):
    request = {"description": "chant elfique mélancolique", "style": "high fantasy, mysterious, Celtic harp",
               "scene_ref": SCENE, **changes.pop("music", {})}
    return Generation(**{"music": request, "provider": "fake-music", "universe_ref": UNIVERSE, **changes})


@pytest.fixture
def setup(tmp_path):
    store = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    gpu, activity = Gpu(), Activity()
    providers = {"fake-image": FakeImageProvider(), "fake-speech": FakeSpeechProvider(), "fake-music": FakeMusicProvider(),
                 "local-music": gpu.provider()}
    queue = JobQueue(store, providers, membership=membership, game_activity=activity)
    yield queue, gpu, activity
    store.close()


def job_of(queue, job):
    with Session(queue.store.engine) as session:
        return session.get(Job, job.id)


def assets(queue, job):
    return [queue.store.get(ident.removeprefix("asset/"), preparer()) for ident in job_of(queue, job).asset_ids]


def test_one_request_gives_three_versions_with_their_metadata(setup):
    """MG-6, §9 : une demande produit 3 versions (2 au choix), avec univers, scène, description, style, durée,
    version, statut « à écouter », modèle et licence."""
    queue, gpu, _ = setup
    job = run(queue.submit(music(provider="default"), preparer()))
    assert job.priority < 0
    run(queue.run_one())
    done = job_of(queue, job)
    assert done.status == "done" and len(done.asset_ids) == 3
    seeds = [call["seed"] for call in gpu.calls]
    assert seeds == [0, 7919, 15838]
    assert gpu.calls[0]["prompt"] == ("chant elfique mélancolique, high fantasy, mysterious, Celtic harp, instrumental, "
                                      "loopable background music") and gpu.calls[0]["bpm"] is None
    for index, asset in enumerate(assets(queue, job)):
        assert (asset.type, asset.mime, asset.universe_ref, asset.campaign_ref) == ("music", "audio/wav", UNIVERSE, None)
        assert (asset.provider, asset.model, asset.cost_amount) == ("local-music", "ace-step-1.5-turbo", 0)
        assert asset.prompt == "chant elfique mélancolique" and asset.lang == "fr"
        assert asset.title == {"fr": f"chant elfique mélancolique — version {index + 1}",
                               "en": f"chant elfique mélancolique — version {index + 1}"}
        assert asset.provenance["license"] == "MIT" and asset.provenance["source"].startswith("ACE-Step 1.5")
        parameters = asset.generation_parameters
        assert parameters["preparation"] is True and parameters["review"] == "to_review"
        assert (parameters["version"], parameters["version_count"], parameters["seed"]) == (index + 1, 3, seeds[index] + 1)
        assert parameters["scene_ref"] == SCENE and parameters["style"] == "high fantasy, mysterious, Celtic harp"
        assert parameters["duration_seconds"] == validate_audio(wav(), "audio/wav")  # durée lue dans le fichier
        assert parameters["loop"] == {"duration_s": 151.5, "start_s": 0.4, "cut_s": 151.9, "jump_db": 1.2,
                                      "similarity": 0.93}
    # Même demande : même job ; une autre graine (« une autre version ») : un nouveau job.
    assert run(queue.submit(music(provider="default"), preparer())).id == job.id
    two = run(queue.submit(music(provider="default", music={"seed": 5, "versions": 2}), preparer()))
    assert two.id != job.id
    run(queue.run_one())
    assert len(job_of(queue, two).asset_ids) == 2


def test_music_runs_after_every_voice_and_image_job(setup):
    """MG-3, ID-11 : un job musique passe après tout job voix ou image, même soumis après lui."""
    queue, _, _ = setup
    first = run(queue.submit(music(), preparer()))
    image = run(queue.submit(Generation(image={"type": "scene", "prompt": "phare", "width": 64, "height": 64},
                                        provider="fake-image", universe_ref=UNIVERSE), preparer()))
    voice = run(queue.submit(Generation(speech={"text": "La brume.", "lang": "fr", "format": "wav"},
                                        provider="fake-speech", universe_ref=UNIVERSE), preparer()))
    order = []
    while run(queue.run_one()):
        order.append(next(job.id for job in (first, image, voice) if job_of(queue, job).status == "done"
                          and job.id not in order))
    assert order == [image.id, voice.id, first.id]


def test_no_music_while_a_game_is_running(setup):
    """§13 : aucune génération pendant une partie ; le job attend (report), puis part quand la partie est finie."""
    queue, gpu, activity = setup
    activity.value = False
    job = run(queue.submit(music(provider="local-music"), preparer()))
    run(queue.run_one())
    assert job_of(queue, job).status == "queued" and gpu.calls == []
    # Report : le job n'est pas repris en boucle tant que la partie dure, les autres jobs passent.
    voice = run(queue.submit(Generation(speech={"text": "Bonjour.", "lang": "fr", "format": "wav"},
                                        provider="fake-speech", universe_ref=UNIVERSE), preparer()))
    assert run(queue.run_one()) is True and job_of(queue, voice).status == "done"
    calls = activity.calls
    assert run(queue.run_one()) is False and activity.calls == calls and job_of(queue, job).status == "queued"
    activity.value, queue.background_hold = True, 0.0
    run(queue.run_one())
    assert job_of(queue, job).status == "done" and len(gpu.calls) == 3


def test_a_game_starting_between_versions_puts_the_job_back(setup):
    """Une partie commence après deux versions : le job repart en file, les versions faites restent acquises, et il
    reprend à la troisième quand la partie est finie (aucune version refaite)."""
    queue, gpu, activity = setup
    answers = iter([True, True, False, True])

    async def free():
        return next(answers)

    activity.free = free
    job = run(queue.submit(music(provider="local-music"), preparer()))
    run(queue.run_one())
    current = job_of(queue, job)
    assert current.status == "queued" and current.asset_ids == [] and len(gpu.calls) == 2
    assert [index for index, _ in current.request["music_done"]] == [0, 1]
    queue.background_hold = 0.0
    run(queue.run_one())
    done = job_of(queue, job)
    assert done.status == "done" and len(done.asset_ids) == 3 and [c["seed"] for c in gpu.calls] == [0, 7919, 15838]
    assert [a.generation_parameters["version"] for a in assets(queue, job)] == [1, 2, 3]


def test_music_yields_to_a_voice_job_between_versions(setup):
    """Dernière priorité, même en cours : un job voix arrivé pendant la musique passe avant la version suivante."""
    queue, gpu, _ = setup
    job = run(queue.submit(music(provider="local-music"), preparer()))
    real = gpu.__call__
    voice = {}

    def during_first_version(request):
        response = real(request)
        if request.url.path == "/music" and not voice:
            voice["job"] = run_in_thread(queue.submit(Generation(
                speech={"text": "Halte !", "lang": "fr", "format": "wav"}, provider="fake-speech",
                universe_ref=UNIVERSE), preparer()))
        return response

    queue.providers["local-music"] = LocalMusicProvider(url="http://gpu:8090",
                                                        transport=httpx.MockTransport(during_first_version))
    run(queue.run_one())
    assert job_of(queue, job).status == "queued" and len(gpu.calls) == 1
    run(queue.run_one())
    assert job_of(queue, voice["job"]).status == "done" and job_of(queue, job).status == "queued"
    run(queue.run_one())
    assert job_of(queue, job).status == "done" and len(gpu.calls) == 3


def run_in_thread(coro):
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


def test_an_interrupted_music_job_resumes_after_a_restart(setup):
    queue, _, _ = setup
    job = run(queue.submit(music(), preparer()))
    with Session(queue.store.engine) as session:
        row = session.get(Job, job.id)
        row.status = "running"
        session.add(row)
        session.commit()
    queue.recover()
    assert job_of(queue, job).status == "queued"
    run(queue.run_one())
    assert job_of(queue, job).status == "done"


def test_fake_music_ignores_the_game_check(setup):
    """Le faux fournisseur n'occupe pas la carte : les piles de test des autres services n'ont pas de hub de partie."""
    queue, _, activity = setup
    activity.value = False
    job = run(queue.submit(music(), preparer()))
    run(queue.run_one())
    assert job_of(queue, job).status == "done" and activity.calls == 0


def test_only_the_preparation_generates_music(setup):
    queue, _, _ = setup
    human = {"sub": "user/gm", "token_use": "user", "scope": ["media:read", "media:generate"], "campaigns": {}}
    with pytest.raises(JobError, match="forbidden"):
        run(queue.submit(music(universe_ref=None), human))
    with pytest.raises(JobError, match="universe_required"):
        run(queue.submit(music(universe_ref=None), preparer()))
    with pytest.raises(ValueError):
        music(music={"versions": 4})
    with pytest.raises(ValueError):
        Generation(music={"description": "x"}, speech={"text": "x"}, provider="default")
    with pytest.raises(ValueError):
        music(music={"lyrics": "la la"})  # les paroles passent par `song`, validées (lot 5)


def test_gpu_worker_absent_or_off_fails_cleanly(setup, tmp_path):
    """§7 : sans PC de calcul, erreur propre à la soumission ; PC éteint, le job échoue vite, rien ne bloque."""
    queue, gpu, _ = setup
    del queue.providers["local-music"]
    with pytest.raises(JobError, match="provider_unavailable"):
        run(queue.submit(music(provider="default"), preparer()))
    queue.providers["local-music"] = gpu.provider()
    gpu.up = False
    job = run(queue.submit(music(provider="default"), preparer()))
    run(queue.run_one())
    failed = job_of(queue, job)
    assert failed.status == "failed" and failed.error_code == "provider_unavailable"
    # Un autre job passe ensuite normalement.
    voice = run(queue.submit(Generation(speech={"text": "Après.", "lang": "fr", "format": "wav"},
                                        provider="fake-speech", universe_ref=UNIVERSE), preparer()))
    run(queue.run_one())
    assert job_of(queue, voice).status == "done"


def test_no_seamless_loop_fails_with_its_own_code(setup):
    queue, gpu, _ = setup
    gpu.loop = False
    job = run(queue.submit(music(provider="local-music"), preparer()))
    run(queue.run_one())
    failed = job_of(queue, job)
    assert failed.status == "failed" and failed.error_code == "loop_not_found" and failed.asset_ids == []


def test_local_music_provider_reads_the_loop_measures():
    gpu = Gpu()
    result = run(gpu.provider().generate(MusicRequest(description="taverne", bpm=112), seed=3))
    assert (result.seed, result.mime, result.provider) == (4, "audio/wav", "local-music")
    assert gpu.calls[-1] == {"prompt": "taverne, instrumental, loopable background music", "seed": 3, "bpm": 112}
    broken = LocalMusicProvider(url="http://gpu:8090", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=wav(), headers={"x-music-seed": "1"})))
    with pytest.raises(ProviderError, match="provider_invalid_response"):
        run(broken.generate(MusicRequest(description="taverne"), seed=1))
    with pytest.raises(ProviderError, match="loop_not_found"):
        run(Gpu(loop=False).provider().generate(MusicRequest(description="taverne"), seed=1))


def test_registry_enables_local_music(monkeypatch):
    monkeypatch.delenv("MEDIA_LOCAL_GPU_URL", raising=False)
    providers = configured_providers()
    assert "local-music" not in providers and isinstance(providers["fake-music"], FakeMusicProvider)
    monkeypatch.setenv("MEDIA_LOCAL_GPU_URL", "http://pc-gtx1080:8090")
    assert isinstance(configured_providers()["local-music"], LocalMusicProvider)


def hub(sessions=None, status=200, body=None):
    calls = []

    def answer(request):
        calls.append(request)
        return httpx.Response(status, json=body if body is not None else {"metrics": {"sessions": sessions}})
    return calls, httpx.MockTransport(answer)


def test_game_activity_reads_running_sessions_from_the_hub():
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    stale = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    calls, transport = hub([{"session_id": "session/a", "name": "Phare", "last_seen": recent}])
    activity = GameActivity("http://rpg-hub:8000/healthz", "jeton", transport=transport)
    assert run(activity.free()) is False and calls[0].headers["x-sante-token"] == "jeton"
    assert run(activity.free()) is False and len(calls) == 1  # lu au plus toutes les 30 s
    for sessions, free in (([], True), ([{"session_id": "session/b", "last_seen": stale}], True),
                           ([{"session_id": "session/c", "last_seen": None}], False),  # lancée, personne encore vu
                           ([{"session_id": "session/d", "name": "Démo"}], False)):  # hub d'avant last_seen
        assert run(GameActivity("http://hub/healthz", "t", transport=hub(sessions)[1]).free()) is free, sessions
    for status, body in ((503, None), (200, {"metrics": {}}), (200, {"status": "ok"})):
        assert run(GameActivity("http://hub/healthz", "t", transport=hub(status=status, body=body)[1]).free()) is False
    assert run(GameActivity(None, "t").free()) is False and run(GameActivity("http://hub/healthz", None).free()) is False


def test_music_jobs_are_counted_on_the_health_page(setup):
    queue, _, _ = setup
    from rpg_media.core.sante import KINDS
    assert "music" in KINDS



def test_rest_music_job_then_codex_reads_the_versions(tmp_path):
    """POST /api/v1/music (même corps que l'outil MCP generate_music) : un job, puis les versions lues par le codex."""
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient
    import jwt
    from rpg_media.api.app import create_app
    from .test_preparation import service
    from .test_storage import headers

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    (tmp_path / "public.json").write_text(json.dumps({"keys": [jwk]}))
    settings = Settings(tmp_path / "data", "sqlite:///" + str(tmp_path / "data" / "media.sqlite"), development=True,
                        issuer="urn:rpg:dev:local", jwks_file=tmp_path / "public.json")
    app = create_app(settings, providers={"fake-music": FakeMusicProvider()}, membership=membership, run_worker=False)
    body = {"music": {"description": "taverne joyeuse", "versions": 2}, "provider": "fake-music", "universe_ref": UNIVERSE}
    with TestClient(app) as client:
        response = client.post("/api/v1/music", json=body, headers=service(key))
        assert response.status_code == 202
        run(client.app.state.queue.run_one())
        job = client.get(response.headers["location"], headers=service(key)).json()
        assert job["status"] == "done" and len(job["asset_ids"]) == 2
        codex = service(key, "service/codex", ["media:read", "media:prepare"])
        view = client.get("/api/v1/assets/" + job["asset_ids"][1].removeprefix("asset/"), headers=codex).json()
        assert view["type"] == "music" and view["provenance"]["license"] == "CC0-1.0"
        gm = headers(key, sub="user/gm", role="gm")
        assert client.post("/api/v1/music", json=body, headers=gm).status_code == 403
        # Rien de préparé n'atteint une partie avant sa diffusion : ni un MJ ni un joueur ne lit une version.
        player = headers(key, sub="user/player", role="player")
        for who in (gm, player):
            ident = job["asset_ids"][0].removeprefix("asset/")
            assert client.get(f"/api/v1/assets/{ident}", headers=who).status_code == 404
            assert client.get(f"/api/v1/assets/{ident}/file", headers=who).status_code == 404
        assert client.post("/api/v1/music", json={**body, "provider": "default"}, headers=service(key)).status_code == 503
