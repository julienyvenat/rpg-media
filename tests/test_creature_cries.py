"""Cris d'animaux (CDC Identité des PNJ, lot 4, ID-10) : banques de sons existantes, catégorie `cry`, source et licence
conservées ; une ambiance ne renvoie jamais un cri et inversement. Les cris se rattachent aux types de créatures du codex."""
import json

import pytest

from rpg_media.providers.images import ProviderError
from rpg_media.providers.sound_banks import CatalogSoundBank, FakeSoundBank, FreesoundBank, SoundRequest, tone
from .test_preparation import finished, freesound_transport, preparer, queue, run, sound  # noqa: F401 - fixture partagée


def test_a_cry_request_is_short_by_default_and_an_ambiance_keeps_its_bounds():
    cry = SoundRequest(query="sanglier", category="cry")
    assert (cry.min_seconds, cry.max_seconds) == (1, 30)
    assert (SoundRequest(query="grotte").min_seconds, SoundRequest(query="grotte").max_seconds) == (5, 600)
    assert SoundRequest(query="loup", category="cry", max_seconds=60).max_seconds == 60
    with pytest.raises(ValueError):
        SoundRequest(query="loup", category="music")


def test_fake_bank_keeps_cries_and_ambiances_apart():
    bank = FakeSoundBank()
    boar = run(bank.find(SoundRequest(query="Sanglier", lang="fr", category="cry")))
    assert boar.bank_id == "boar" and boar.license == "CC0-1.0"
    with pytest.raises(ProviderError):
        run(bank.find(SoundRequest(query="sanglier")))  # une ambiance « sanglier » n'est pas un cri
    with pytest.raises(ProviderError):
        run(bank.find(SoundRequest(query="grotte", category="cry")))


def test_fake_bank_has_the_demo_quay_ambiance():
    """La musique de la scène du quai de la démo de recette cherche « Quai des Brumes ambience » (préprod, YVE-289)."""
    harbor = run(FakeSoundBank().find(SoundRequest(query="Quai des Brumes ambience", lang="en")))
    assert harbor.bank_id == "harbor" and harbor.license == "CC0-1.0"
    with pytest.raises(ProviderError):
        run(FakeSoundBank().find(SoundRequest(query="Quai des Brumes", category="cry")))


def test_a_cry_job_keeps_its_category_and_ambiance_jobs_keep_their_fingerprint(queue):
    job = run(queue.submit(sound("vache", sound={"query": "vache", "lang": "fr", "category": "cry"}), preparer()))
    done = finished(queue, job, preparer())
    assert done.status == "done", done.error_code
    asset = queue.store.get(done.asset_ids[0].removeprefix("asset/"), preparer())
    assert asset.type == "music" and asset.generation_parameters["request"]["category"] == "cry"
    assert asset.generation_parameters["bank"]["id"] == "cow" and asset.provenance["license"] == "CC0-1.0"
    # Une ambiance explicite et une ambiance d'avant le lot 4 sont le même job (même empreinte).
    explicit = sound(sound={"query": "grotte humide", "lang": "fr", "category": "ambiance"})
    assert run(queue.submit(explicit, preparer())).id == run(queue.submit(sound(), preparer())).id


def test_catalog_indexes_cries_by_creature(tmp_path):
    (tmp_path / "loup-hurlement.mp3").write_bytes(b"ID3wolf")
    (tmp_path / "foret-loups.wav").write_bytes(tone("forest"))
    (tmp_path / "catalog.json").write_text(json.dumps([
        {"file": "foret-loups.wav", "tags": ["forêt", "loup", "nuit"], "title": "Forêt la nuit", "source": "BigSoundBank",
         "license": "BigSoundBank (libre de droits)", "attribution": "Joseph Sardin, BigSoundBank.com"},
        {"file": "loup-hurlement.mp3", "category": "cry", "tags": ["loup", "wolf", "monster/wolf"], "title": "Hurlement de loup",
         "source": "Freesound", "license": "CC0-1.0", "attribution": "« Wolf howl » par someone (Freesound)",
         "url": "https://freesound.org/s/7/"}]))
    bank = CatalogSoundBank(tmp_path)
    cry = run(bank.find(SoundRequest(query="loup", category="cry")))
    assert cry.title == "Hurlement de loup" and cry.mime == "audio/mpeg" and cry.url == "https://freesound.org/s/7/"
    assert run(bank.find(SoundRequest(query="loup"))).title == "Forêt la nuit"
    assert run(bank.find(SoundRequest(query="wolf", category="cry"))).bank_id == "loup-hurlement.mp3"


def test_freesound_cries_are_searched_as_short_sounds():
    calls = []
    bank = FreesoundBank(api_key="k", transport=freesound_transport(calls))
    run(bank.find(SoundRequest(query="boar grunt", category="cry")))
    assert calls[0].url.params["filter"] == "duration:[1 TO 30]"
