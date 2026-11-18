import asyncio

import pytest

from rpg_media.config import Settings
from rpg_media.core.ambiance import AmbianceBoard, AmbianceError, sound_presets_from_env
from rpg_media.core.jobs import JobQueue
from rpg_media.core.storage import AssetStore
from rpg_media.providers.speech import FakeSpeechProvider, validate_audio


def run(coro):
    return asyncio.run(coro)


def identity():
    return {"sub": "user/alice", "token_use": "user", "campaigns": {"campaign/alpha": "gm"},
            "scope": ["media:read", "media:generate"]}


async def membership(principal, campaign):
    return principal["campaigns"].get(campaign)


@pytest.fixture
def queue(tmp_path):
    store = AssetStore(Settings(tmp_path, "sqlite:///" + str(tmp_path / "media.sqlite")))
    value = JobQueue(store, {"fake": FakeSpeechProvider()}, membership=membership)
    yield value
    store.close()


ENV = {"MEDIA_AMBIANCE_SOUND_BASE_URL": "https://sons.example.org/pack",
       "MEDIA_AMBIANCE_SOUND_PRESETS": "taverne=tavern.ogg, combat=fx/combat.ogg"}


def test_presets_built_from_configurable_url_without_embedded_audio():
    presets = sound_presets_from_env(ENV)
    assert presets["taverne"].url == "https://sons.example.org/pack/tavern.ogg"
    assert presets["combat"].url == "https://sons.example.org/pack/fx/combat.ogg"
    assert sound_presets_from_env({}) == {}


@pytest.mark.parametrize("env,code", [
    ({"MEDIA_AMBIANCE_SOUND_PRESETS": "a=b.ogg"}, "sound_base_url_missing"),
    ({**ENV, "MEDIA_AMBIANCE_SOUND_BASE_URL": "http://sons.example.org"}, "invalid_sound_base_url"),
    ({**ENV, "MEDIA_AMBIANCE_SOUND_BASE_URL": "https://u:p@sons.example.org"}, "invalid_sound_base_url"),
    ({**ENV, "MEDIA_AMBIANCE_SOUND_PRESETS": "a=../x.ogg"}, "invalid_sound_preset"),
    ({**ENV, "MEDIA_AMBIANCE_SOUND_PRESETS": "A=x.ogg"}, "invalid_sound_preset"),
    ({**ENV, "MEDIA_AMBIANCE_SOUND_PRESETS": "a=x.ogg,a=y.ogg"}, "duplicate_sound_preset"),
])
def test_invalid_sound_configuration_refused(env, code):
    with pytest.raises(AmbianceError, match=code):
        sound_presets_from_env(env)


def test_loopback_http_allowed_for_local_sound_server():
    env = {**ENV, "MEDIA_AMBIANCE_SOUND_BASE_URL": "http://127.0.0.1:9000"}
    assert sound_presets_from_env(env)["taverne"].url == "http://127.0.0.1:9000/tavern.ogg"


def board():
    value = AmbianceBoard(sound_presets_from_env(ENV))
    value.add_scene("taverne", "La taverne", "Le feu crépite.", visuals=("asset/a", "asset/b"), sound="taverne")
    return value


def test_visual_selection_per_scene():
    value = board()
    assert value.scene("taverne").visual == "asset/a"
    assert value.select_visual("taverne", "asset/b").visual == "asset/b"
    with pytest.raises(AmbianceError, match="unknown_visual"):
        value.select_visual("taverne", "asset/zzz")
    with pytest.raises(AmbianceError, match="scene_not_found"):
        value.select_visual("absente", "asset/a")


def test_scene_validation():
    value = board()
    with pytest.raises(AmbianceError, match="scene_exists"):
        value.add_scene("taverne", "x", "y")
    with pytest.raises(AmbianceError, match="unknown_sound_preset"):
        value.add_scene("cave", "Cave", "Il fait noir.", sound="inconnu")
    with pytest.raises(AmbianceError, match="invalid_scene"):
        value.add_scene("Mauvais Id", "x", "y")
    with pytest.raises(AmbianceError, match="invalid_scene"):
        value.add_scene("vide", "Vide", "  ")


def test_open_scene_generates_narration_with_fake_provider_via_real_queue(queue):
    value = board()
    value.select_visual("taverne", "asset/b")
    opened = run(value.open_scene(queue, identity(), "taverne", campaign_ref="campaign/alpha"))
    assert opened["visual"] == "asset/b" and opened["sound_url"].endswith("/pack/tavern.ogg")
    assert opened["narration"]["status"] == "queued"
    run(queue.run_one())
    job = queue.get(opened["narration"]["job_id"].removeprefix("job/"), identity())
    assert job.status == "done" and len(job.asset_ids) == 1
    asset = queue.store.get(job.asset_ids[0].removeprefix("asset/"), identity())
    assert asset.provider == "fake-speech" and asset.mime == "audio/wav"
    assert validate_audio(queue.store.blob_path(asset).read_bytes(), asset.mime) > 0


def test_open_scene_narration_failure_does_not_block_scene(queue):
    value = board()
    opened = run(value.open_scene(queue, identity(), "taverne", campaign_ref="campaign/beta"))
    assert opened["narration"] == {"job_id": None, "status": "skipped", "error": "forbidden"}
    assert opened["sound_url"] and opened["visual"] == "asset/a"
