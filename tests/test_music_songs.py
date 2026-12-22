"""CDC Musique générée en local, lot 5 (MG-12 à MG-14, §7) : chansons du monde du jeu, jamais générées sans paroles
validées par le créateur, FR et EN."""
import asyncio
import hashlib
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import httpx
import pytest

from rpg_media.core.jobs import Generation, JobError
from rpg_media.providers.images import ProviderError
from rpg_media.providers.local_gpu import LocalMusicProvider
from rpg_media.providers.music import FakeMusicProvider, MusicRequest
from .test_music import Gpu, assets, job_of, music, run, setup  # noqa: F401 (fixture)
from .test_piper_speech import wav
from .test_preparation import preparer

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker.app import create_app  # noqa: E402

LYRICS = ("[Verse 1]\nAu Sanglier d'or on boit jusqu'au matin\nLe vieux Thalgrim chante en frappant du poing\n"
          "[Chorus]\nLevez vos chopes, compagnons de route")
CREATOR = "user/7f9c2d4e-0000-4000-8000-000000000001"


def song(lyrics=LYRICS, lang="fr", **changes):
    approval = {"by": CREATOR, "at": "2026-12-22T21:00:00Z",
                "lyrics_sha256": hashlib.sha256(lyrics.encode()).hexdigest()}
    return {"lyrics": lyrics, "lang": lang, "approval": {**approval, **changes.pop("approval", {})}, **changes}


class SongGpu(Gpu):
    """/music d'une chanson : pas de boucle, la durée de la chanson dans `x-song-seconds`."""
    def __call__(self, request):
        if request.url.path == "/music" and "lyrics" in request.content.decode():
            import json
            body = json.loads(request.content)
            self.calls.append(body)
            return httpx.Response(200, content=wav(), headers={
                "content-type": "audio/wav", "x-music-seed": str(body["seed"]), "x-song-seconds": "118.5",
                "x-song-start": "0.3"})
        return super().__call__(request)


def test_a_song_needs_lyrics_approved_by_the_creator():
    """MG-13 : pas de chanson sans validation des paroles ; la validation porte sur ces paroles-là, mot pour mot."""
    assert MusicRequest(description="chant de taverne", song=song()).song.lang == "fr"
    for broken in ({"approval": None}, {"approval": {"lyrics_sha256": "0" * 64}}, {"approval": {"by": "service/codex"}},
                   {"approval": {"by": ""}}):
        body = song(**{k: v for k, v in broken.items() if k != "approval"})
        body["approval"] = None if broken.get("approval") is None else {**body["approval"], **broken["approval"]}
        with pytest.raises(ValueError):
            MusicRequest(description="chant de taverne", song=body)
    with pytest.raises(ValueError):
        MusicRequest(description="chant", song=song(lang="de"))
    with pytest.raises(ValueError):
        MusicRequest(description="chant", song=song(lyrics=""))
    edited = song()
    edited["lyrics"] += "\nUn vers ajouté après la validation"
    with pytest.raises(ValueError, match="lyrics_not_approved"):
        MusicRequest(description="chant", song=edited)


def test_the_provider_never_sings_unapproved_lyrics():
    """Acceptation du lot 5 (test du fournisseur) : même une demande construite sans validation n'atteint pas le PC."""
    gpu = SongGpu()
    unchecked = MusicRequest.model_construct(**{**MusicRequest(description="chant").model_dump(),
                                                "song": MusicRequest(description="x", song=song()).song.model_copy(
                                                    update={"lyrics": "paroles jamais validées"})})
    with pytest.raises(ProviderError, match="lyrics_not_approved"):
        run(gpu.provider().generate(unchecked, seed=1))
    with pytest.raises(ProviderError, match="lyrics_not_approved"):
        run(FakeMusicProvider().generate(unchecked, seed=1))
    assert gpu.calls == []


@pytest.mark.parametrize("lang", ["fr", "en"])
def test_an_approved_song_is_sung_in_its_language(lang):
    """MG-12, §7 : la chanson est chantée, en FR ou en EN, sans « instrumental » ni découpe en boucle."""
    gpu = SongGpu()
    lyrics = LYRICS if lang == "fr" else "[Verse 1]\nAt the Golden Boar we drink until the dawn"
    request = MusicRequest(description="chant de taverne", style="folk, luth", lang="fr", song=song(lyrics, lang))
    result = run(gpu.provider().generate(request, seed=4))
    call = gpu.calls[-1]
    assert call["prompt"] == f"chant de taverne, folk, luth, song with clear {'French' if lang == 'fr' else 'English'} vocals"
    assert (call["lyrics"], call["vocal_language"], call["seed"]) == (lyrics, lang, 4)
    assert "instrumental" not in call["prompt"] and "loop" not in call["prompt"]
    assert result.loop == {} and result.song == {"duration_s": 118.5, "start_s": 0.3}


def test_song_job_keeps_its_approved_lyrics_on_each_version(setup):  # noqa: F811
    """§9 : chaque version garde ses paroles, leur langue et leur validation ; « à écouter » comme un morceau."""
    queue, _, _ = setup
    with pytest.raises(JobError, match="forbidden"):  # seul le codex, qui tient la validation, soumet une chanson
        run(queue.submit(music(music={"song": song()}), preparer()))
    job = run(queue.submit(music(music={"song": song()}), preparer("service/codex")))
    run(queue.run_one())
    done = job_of(queue, job)
    assert done.status == "done" and len(done.asset_ids) == 3
    for asset in assets(queue, job):
        parameters = asset.generation_parameters
        assert parameters["song"] == {"lyrics": LYRICS, "lang": "fr", "approval": song()["approval"]}
        assert parameters["review"] == "to_review" and parameters["loop"] == {}
    # Une instrumentale et une chanson de même description sont deux demandes différentes.
    assert run(queue.submit(music(), preparer())).id != job.id
    # Sans validation, rien n'entre dans la file.
    with pytest.raises(ValueError):
        music(music={"song": {**song(), "approval": None}})
    assert isinstance(Generation(music={"description": "x", "song": song()}, provider="fake-music",
                                 universe_ref=music().universe_ref).music.song.approval.by, str)


def test_worker_sings_lyrics_without_looping():
    """Serveur GPU : une chanson passe ses paroles et sa langue au moteur et rend sa durée, sans mesures de boucle."""
    from .test_gpu_worker import FakeBackend

    backend = FakeBackend()
    client = TestClient(create_app(backend))
    response = client.post("/music", json={"prompt": "tavern song", "seed": 2, "lyrics": "[Verse]\nla", "vocal_language": "en"})
    assert response.status_code == 200
    assert backend.calls[-1] == ("music", "tavern song", None, 2, "[Verse]\nla", "en")
    assert response.headers["x-song-seconds"] == "118.000" and "x-loop-cut" not in response.headers
    for body in ({"prompt": "x", "lyrics": "la"}, {"prompt": "x", "vocal_language": "fr"},
                 {"prompt": "x", "lyrics": "la", "vocal_language": "de"}, {"prompt": "x", "lyrics": "x" * 4001,
                                                                           "vocal_language": "fr"}):
        assert client.post("/music", json=body).status_code == 422, body
    provider = LocalMusicProvider(url="http://gpu:8090", transport=httpx.ASGITransport(app=create_app(backend)))
    request = MusicRequest(description="tavern", song=song("[Verse]\nla", "en"))
    result = asyncio.run(provider.generate(request, seed=2))
    assert result.song == {"duration_s": 118.0, "start_s": 0.25} and result.loop == {}


def test_music_process_sings_and_trims_a_song(tmp_path):
    """Processus de la musique : la chanson n'est pas bouclée (une coupe tomberait au milieu d'un vers) ; ses
    silences de bord sont retirés, elle tient sous le plafond des assets ; une chanson inutilisable essaie une autre
    graine."""
    np = pytest.importorskip("numpy")
    from gpu_worker import loop, music
    from .test_music_loop import SR, track

    calls = []

    def generate(model, prompt, bpm, seed, lyrics=None, vocal_language=None):
        calls.append((seed, lyrics, vocal_language))
        if seed == 1:
            return np.zeros((2, SR * 120), dtype=np.float32), SR
        return track(seconds=104.0, silence_start=1.0, fade=2.0, silence_end=3.0), SR

    result = music.run({"prompt": "p", "bpm": None, "seeds": [1, 2], "out": str(tmp_path), "lyrics": "[Verse]\nla",
                        "vocal_language": "fr"}, engine=(lambda: "model", generate))
    assert calls == [(1, "[Verse]\nla", "fr"), (2, "[Verse]\nla", "fr")]
    assert result["seed"] == 2 and result["song"] is True and 98 <= result["duration_s"] <= 100.5
    assert 0.9 <= result["start_s"] <= 1.1 and "cut_s" not in result
    assert (tmp_path / "loop.wav").read_bytes().startswith(b"RIFF")
    long_song = np.tile(track(), (1, 2))
    trimmed, _ = loop.make_song(long_song, SR)
    assert trimmed.shape[1] <= loop.MAX_LOOP_S * SR
