"""Portrait animé pré-généré (CDC Identité visuelle et sonore des PNJ v1.2, ID-14, lot 6).

Le codex demande, pour chaque réplique enregistrée d'un PNJ au portrait confirmé, une vidéo du portrait qui parle
pendant la durée de la réplique. rpg-media la fait faire par LivePortrait sur le PC de calcul local, en dernière priorité
(après la génération par lot, ID-11), jamais pendant une partie : c'est un travail de nuit, jamais en direct.
"""
import asyncio
import base64
import io
import json

import httpx
from PIL import Image
import pytest
from sqlmodel import Session

from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue
from rpg_media.core.models import Job
from rpg_media.core.storage import AssetStore
from rpg_media.providers.animation import FakeAnimationProvider, fake_webm
from rpg_media.providers.images import FakeImageProvider
from rpg_media.providers.local_gpu import LocalAnimationProvider
from rpg_media.providers.speech import FakeSpeechProvider
from .test_music import Activity
from .test_piper_speech import wav
from .test_preparation import UNIVERSE, membership, preparer, rest, service, upload  # noqa: F401 (fixture rest)

CODEX = ["media:generate", "media:prepare", "media:read"]


def run(coro):
    return asyncio.run(coro)


def codex():
    return preparer("service/codex", CODEX)


class Gpu:
    """Serveur GPU simulé : /health, puis /animate rend une vidéo WebM."""
    def __init__(self, up=True, video=None):
        self.up, self.video, self.calls = up, video, []

    def __call__(self, request):
        if not self.up:
            raise httpx.ConnectError("down")
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        self.calls.append(json.loads(request.content))
        return httpx.Response(200, content=self.video or fake_webm(), headers={"content-type": "video/webm"})

    def provider(self):
        return LocalAnimationProvider(url="http://gpu:8090", transport=httpx.MockTransport(self))


def png(size=(64, 96)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 120, 60)).save(buffer, format="PNG")
    return buffer.getvalue()


def stored(queue, content, kind, mime, universe=UNIVERSE, **parameters):
    return queue.store.create_many([(content, dict(
        type=kind, mime=mime, request_fingerprint="0" * 64, owner_sub="service/codex", campaign_ref=None,
        universe_ref=universe, prompt="Thalgrim", provider="upload", model="upload", lang="fr",
        cost_amount=0, cost_currency="EUR", provenance={}, generation_parameters={"preparation": True, **parameters}))])[0]


def animation(portrait, voice, **changes):
    return Generation(**{"animation": {"portrait_asset_id": portrait.id.removeprefix("asset/"),
                                       "voice_asset_id": voice.id.removeprefix("asset/")},
                         "provider": "default", "universe_ref": UNIVERSE, **changes})


@pytest.fixture
def setup(tmp_path):
    store = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    gpu, activity = Gpu(), Activity()
    providers = {"fake-image": FakeImageProvider(), "fake-speech": FakeSpeechProvider(),
                 "fake-animation": FakeAnimationProvider(), "local-animation": gpu.provider()}
    queue = JobQueue(store, providers, membership=membership, game_activity=activity)
    portrait = stored(queue, png(), "portrait", "image/png")
    voice = stored(queue, wav(), "voice", "audio/wav")
    yield queue, gpu, activity, portrait, voice
    store.close()


def job_of(queue, job):
    with Session(queue.store.engine) as session:
        return session.get(Job, job.id)


def test_a_line_gets_its_talking_portrait_after_the_batch(setup):
    """ID-14 : la vidéo dure le temps de la réplique, dérive du portrait et de l'audio, coût nul, préparation d'univers."""
    queue, gpu, _, portrait, voice = setup
    job = run(queue.submit(animation(portrait, voice), codex()))
    assert job.priority < 0  # après la génération par lot (ID-11), comme la musique
    run(queue.run_one())
    done = job_of(queue, job)
    assert done.status == "done", done.error_code
    asset = queue.store.get(done.asset_ids[0].removeprefix("asset/"), codex())
    assert (asset.type, asset.mime, asset.universe_ref, asset.campaign_ref) == ("animation", "video/webm", UNIVERSE, None)
    assert (asset.provider, asset.model, asset.cost_amount) == ("local-animation", "liveportrait", 0)
    assert asset.provenance["license"] == "MIT"
    parameters = asset.generation_parameters
    assert parameters["preparation"] is True
    assert parameters["animation_of"] == {"portrait": "media:asset/" + portrait.id.removeprefix("asset/"),
                                          "voice": "media:asset/" + voice.id.removeprefix("asset/")}
    seconds = parameters["duration_seconds"]
    assert 0 < seconds < 5
    # Le serveur reçoit le portrait et la durée de la réplique, jamais son texte ni son audio.
    assert gpu.calls == [{"image": base64.b64encode(png()).decode(), "seconds": seconds}]
    assert queue.store.blob_path(asset).read_bytes()[:4] == b"\x1a\x45\xdf\xa3"
    # Même portrait, même réplique : même job, rien n'est refait.
    assert run(queue.submit(animation(portrait, voice), codex())).id == job.id


def test_animation_waits_for_the_night(setup):
    """Jamais en direct : pendant une partie ou PC éteint, le job reste en file et repart plus tard."""
    queue, gpu, activity, portrait, voice = setup
    activity.value = False
    job = run(queue.submit(animation(portrait, voice), codex()))
    run(queue.run_one())
    assert job_of(queue, job).status == "queued" and gpu.calls == []
    activity.value, gpu.up, queue.background_hold = True, False, 0.0
    run(queue.run_one())
    assert job_of(queue, job).status == "queued"
    gpu.up, queue.background_hold = True, 0.0
    run(queue.run_one())
    assert job_of(queue, job).status == "done"


def test_animation_yields_to_voices_and_images(setup):
    """Une voix ou une image arrivée entre-temps passe avant l'animation (ID-11)."""
    queue, gpu, _, portrait, voice = setup
    late = run(queue.submit(animation(portrait, voice), codex()))
    speech = run(queue.submit(Generation(speech={"text": "Bienvenue.", "lang": "fr", "format": "wav"},
                                         provider="fake-speech", universe_ref=UNIVERSE), preparer()))
    run(queue.run_one())
    assert job_of(queue, speech).status == "done" and job_of(queue, late).status == "queued"


def test_animation_is_for_preparation_only(setup):
    """Seule la préparation (media:prepare) demande une animation, d'un portrait et d'une voix de son univers."""
    queue, _, _, portrait, voice = setup
    player = {"sub": "user/ana", "token_use": "user", "scope": ["media:generate"], "campaigns": {"campaign/c": "gm"}}
    with pytest.raises(JobError) as error:
        run(queue.submit(animation(portrait, voice, universe_ref=None, campaign_ref="campaign/c"), player))
    assert error.value.code == "forbidden"
    elsewhere = stored(queue, png((32, 48)), "portrait", "image/png", universe="codex:universe/autre")
    with pytest.raises(JobError) as error:
        run(queue.submit(animation(elsewhere, voice), codex()))
    assert error.value.code == "reference_not_found"
    with pytest.raises(JobError) as error:
        run(queue.submit(animation(voice, voice), codex()))  # une voix n'est pas un portrait
    assert error.value.code == "reference_not_found"


def test_a_new_portrait_gives_a_new_animation(setup):
    queue, _, _, portrait, voice = setup
    first = run(queue.submit(animation(portrait, voice), codex()))
    other = stored(queue, png((80, 120)), "portrait", "image/png")
    assert run(queue.submit(animation(other, voice), codex())).id != first.id


def test_invalid_video_is_refused(setup):
    queue, gpu, _, portrait, voice = setup
    gpu.video = b"<html>not a video</html>"
    job = run(queue.submit(animation(portrait, voice), codex()))
    run(queue.run_one())
    done = job_of(queue, job)
    assert done.status == "failed" and done.asset_ids == []


def test_interrupted_animation_goes_back_to_the_queue(setup):
    """Rien de facturable : une animation coupée par un arrêt du service repart au démarrage, comme la musique."""
    queue, _, _, portrait, voice = setup
    job = run(queue.submit(animation(portrait, voice), codex()))
    queue.claim()
    queue.recover()
    assert job_of(queue, job).status == "queued"


def test_rest_animation_of_a_creator_portrait(rest):
    """Le codex soumet par `POST /api/v1/animations` ; la vidéo se relit comme les autres médias de préparation."""
    client, key = rest
    client.app.state.queue.providers["fake-animation"] = FakeAnimationProvider()
    auth = service(key, "service/codex", CODEX)
    portrait = upload(client, auth, content=png(), title="Thalgrim").json()["asset_ref"].removeprefix("media:asset/")
    voice = upload(client, auth, kind="voice", content=wav(), mime="audio/wav", title="Salut").json()["asset_ref"]
    body = {"animation": {"portrait_asset_id": portrait, "voice_asset_id": voice.removeprefix("media:asset/")},
            "provider": "fake-animation", "universe_ref": UNIVERSE}
    response = client.post("/api/v1/animations", json=body, headers=auth)
    assert response.status_code == 202, response.text
    run(client.app.state.queue.run_one())
    job = client.get(response.headers["location"], headers=auth).json()
    assert job["status"] == "done" and job["priority"] == "normal", job
    ident = job["asset_ids"][0].removeprefix("asset/")
    assert client.get(f"/api/v1/assets/{ident}", headers=auth).json()["type"] == "animation"
    video = client.get(f"/api/v1/assets/{ident}/file", headers=auth)
    assert video.status_code == 200 and video.headers["content-type"] == "video/webm"
    # Un service de campagne (la table) ne lit pas un média de préparation : il passe par le codex.
    table = service(key, "service/table", ["media:read"])
    assert client.get(f"/api/v1/assets/{ident}", headers=table).status_code == 404


def test_a_waiting_animation_never_holds_back_newer_music(setup):
    """PC éteint : l'animation repasse en fin de file ; la musique soumise après elle est prise et échoue vite."""
    from rpg_media.providers.music import FakeMusicProvider
    queue, gpu, _, portrait, voice = setup
    queue.providers["fake-music"] = FakeMusicProvider()
    gpu.up = False
    waiting = run(queue.submit(animation(portrait, voice), codex()))
    run(queue.run_one())
    music = run(queue.submit(Generation(music={"description": "chant", "scene_ref": None}, provider="fake-music",
                                        universe_ref=UNIVERSE), preparer()))
    for _ in range(2):  # l'animation, plus ancienne, est reprise une fois, repasse derrière, puis vient la musique
        queue.background_hold = 0.0
        run(queue.run_one())
    assert job_of(queue, music).status == "done" and job_of(queue, waiting).status == "queued"


def test_lines_longer_than_twenty_seconds_are_not_animated(setup):
    queue, _, _, portrait, _ = setup
    long_voice = stored(queue, wav(22050 * 21), "voice", "audio/wav")
    with pytest.raises(JobError) as error:
        run(queue.submit(animation(portrait, long_voice), codex()))
    assert error.value.code == "animation_too_long"
