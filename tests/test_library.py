"""Bibliothèque libre de droits du pupitre d'ambiance (CDC Pupitre d'ambiance, lot 0, PA-10 à PA-13)."""
from dataclasses import replace
import hashlib
import json
import stat

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import jwt
from pydantic import ValidationError
import pytest

from rpg_media.api.app import create_app
from rpg_media.library import AMBIANCES, CUES, DEFAULT_STYLE, LICENSES, MODES, STYLES, Library, Track, load_library
from rpg_media.library.fetch import FetchError, fetch
from .test_storage import headers, settings


def track(**changes):
    content = changes.pop("content", b"son")
    return {"id": "track/essai", "kind": "music", "title": "Essai", "author": "Auteur", "ambiances": ["combat"],
            "style": "epique", "duration_seconds": 60, "license": "CC0-1.0",
            "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
            "attribution": {"en": "Essai by Auteur", "fr": "Essai par Auteur"}, "source": "freesound",
            "page_url": "https://freesound.org/people/a/sounds/1/", "download_url": "https://cdn.freesound.org/a.mp3",
            "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content), "verified_on": "2026-12-03",
            **changes}


def test_packaged_library_has_a_music_track_for_every_ambiance():
    # §13 : sans l'infrastructure de Julien et sans Deezer, la partie a du son.
    library = load_library()
    for ambiance in AMBIANCES:
        assert len(library.tracks(ambiance=ambiance, kind="music")) >= 2, ambiance
    assert {t.style for t in library.tracks()} <= set(STYLES)
    assert len({t.id for t in library.tracks()}) == len(library.tracks())


def test_every_music_style_covers_the_three_modes():
    # Lot 4 (PA-4) : le style de l'univers trouve une musique en narration, en exploration et en combat.
    library = load_library()
    styles = {t.style for t in library.tracks(kind="music")}
    assert DEFAULT_STYLE in styles and {"medieval", "celtique", "epique", "sombre"} <= styles
    for style in styles:
        for mode in MODES:
            assert library.tracks(ambiance=mode, style=style, kind="music"), (style, mode)


def test_packaged_library_has_a_short_sfx_for_every_cue():
    # §5.3 : « les coups ont leurs bruitages » ; la table joue un bruitage court par coup résolu, dans le style de l'univers
    # s'il y en a un, sinon dans le style par défaut.
    library = load_library()
    for cue in CUES:
        found = [t for t in library.tracks(kind="sfx") if cue in t.cues]
        assert found and any(t.style == DEFAULT_STYLE for t in found), cue
        assert all(t.duration_seconds <= 5 for t in found), cue
    assert not [t for t in library.tracks(kind="music") if t.cues]


def test_packaged_library_traces_rights_track_by_track():
    for item in load_library().tracks():
        assert item.license in LICENSES and item.license_url.startswith("https://creativecommons.org/")
        assert item.attribution.en and item.attribution.fr and item.page_url.startswith("https://")
        assert item.duration_seconds > 0 and item.verified_on


@pytest.mark.parametrize("change", [
    {"license": ""}, {"license": "CC-BY-NC-4.0"}, {"license": None}, {"attribution": {"en": "x"}},
    {"ambiances": []}, {"ambiances": ["disco"]}, {"style": "jazz"}, {"duration_seconds": 0},
    {"download_url": "http://incompetech.com/a.mp3"}, {"sha256": "abc"}, {"id": "essai"},
    {"cues": ["explosion"]}, {"cues": ["hit"]},
])
def test_track_without_verified_rights_or_classification_is_rejected(change):
    with pytest.raises(ValidationError):
        Track.model_validate(track(**change))


def test_filters_by_ambiance_style_and_kind():
    library = Library([Track.model_validate(track()),
                       Track.model_validate(track(id="track/b", ambiances=["combat", "tension"], style="sombre")),
                       Track.model_validate(track(id="track/c", kind="sfx", ambiances=["taverne"]))])
    assert [t.id for t in library.tracks(ambiance="combat")] == ["track/essai", "track/b"]
    assert [t.id for t in library.tracks(ambiance="combat", style="sombre")] == ["track/b"]
    assert [t.id for t in library.tracks(kind="sfx")] == ["track/c"]
    assert library.get("track/b").style == "sombre" and library.get("track/z") is None


def manifest(tmp_path, *items):
    path = tmp_path / "library.json"
    path.write_text(json.dumps(list(items)))
    return path


def opener(files):
    calls = []

    def open_url(url):
        calls.append(url)
        return files[url]
    open_url.calls = calls
    return open_url


def test_fetch_downloads_checks_sha256_and_skips_present_files(tmp_path):
    path = manifest(tmp_path, track(content=b"abc"))
    target = tmp_path / "library"
    get = opener({"https://cdn.freesound.org/a.mp3": b"abc"})
    assert fetch(path, target, open_url=get) == ["track/essai"]
    assert (target / "essai.mp3").read_bytes() == b"abc"
    # L'image Docker copie les fichiers de root : le service (utilisateur rpg) doit pouvoir les lire.
    assert stat.S_IMODE((target / "essai.mp3").stat().st_mode) == 0o644
    assert fetch(path, target, open_url=get) == [] and len(get.calls) == 1


def test_fetch_refuses_a_file_whose_content_changed(tmp_path):
    path = manifest(tmp_path, track(content=b"abc"))
    target = tmp_path / "library"
    with pytest.raises(FetchError, match="track/essai"):
        fetch(path, target, open_url=opener({"https://cdn.freesound.org/a.mp3": b"autre"}))
    assert not list(target.iterdir())


def test_fetch_refuses_an_identifier_that_leaves_the_directory(tmp_path):
    path = manifest(tmp_path, track(id="track/../evasion", content=b"abc"))
    with pytest.raises(FetchError, match="invalid track id"):
        fetch(path, tmp_path / "library", open_url=opener({"https://cdn.freesound.org/a.mp3": b"abc"}))
    assert not (tmp_path / "evasion.mp3").exists()


def test_fetch_leaves_no_partial_file_when_writing_fails(tmp_path, monkeypatch):
    from rpg_media.library import fetch as module
    monkeypatch.setattr(module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disque plein")))
    target = tmp_path / "library"
    with pytest.raises(OSError):
        fetch(manifest(tmp_path, track(content=b"abc")), target,
              open_url=opener({"https://cdn.freesound.org/a.mp3": b"abc"}))
    assert not list(target.iterdir())


def test_cli_fetch_validates_the_manifest_then_downloads(tmp_path, monkeypatch, capsys):
    from rpg_media import cli
    from rpg_media.library import fetch as module
    monkeypatch.setenv("MEDIA_LIBRARY_MANIFEST", str(manifest(tmp_path, track(content=b"abc"))))
    monkeypatch.setattr(module, "download", opener({"https://cdn.freesound.org/a.mp3": b"abc"}))
    assert cli.main(["library", "fetch", str(tmp_path / "lib")]) == 0
    assert capsys.readouterr().out == "track/essai\n" and (tmp_path / "lib" / "essai.mp3").is_file()
    monkeypatch.setenv("MEDIA_LIBRARY_MANIFEST", str(manifest(tmp_path, track(license="Proprietary"))))
    with pytest.raises(ValidationError):
        cli.main(["library", "fetch", str(tmp_path / "other")])
    assert not (tmp_path / "other").exists()


@pytest.fixture
def rest(settings, tmp_path, monkeypatch):
    content = b"ID3 musique"
    path = manifest(tmp_path, track(content=content),
                    track(id="track/absente", kind="sfx", ambiances=["taverne"], style="medieval", cues=["hit"]))
    library = tmp_path / "library"
    library.mkdir()
    (library / "essai.mp3").write_bytes(content)
    monkeypatch.setenv("MEDIA_LIBRARY_MANIFEST", str(path))
    monkeypatch.setenv("MEDIA_LIBRARY_DIR", str(library))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    jwks = tmp_path / "public.json"
    jwks.write_text(json.dumps({"keys": [jwk]}))
    app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=jwks),
                     membership=lambda *a: None, run_worker=False)
    with TestClient(app) as client:
        yield client, key, content


def test_rest_lists_the_library_with_labels_and_availability(rest):
    client, key, _ = rest
    body = client.get("/api/v1/library", headers=headers(key)).json()
    assert {a["id"] for a in body["ambiances"]} == set(AMBIANCES)
    assert body["ambiances"][0]["label"].keys() == {"en", "fr"} and {s["id"] for s in body["styles"]} == set(STYLES)
    items = {t["id"]: t for t in body["items"]}
    assert items["track/essai"]["available"] and items["track/essai"]["audio_url"] == "/api/v1/library/tracks/essai/audio"
    assert items["track/essai"]["license"] == "CC0-1.0" and "sha256" not in items["track/essai"]
    # Lot 4 : style par défaut, et adresse publique d'origine du même fichier (option Music Assistant).
    assert body["default_style"] == DEFAULT_STYLE == "medieval"
    assert items["track/essai"]["source_url"] == "https://cdn.freesound.org/a.mp3"
    assert not items["track/absente"]["available"]
    # §5.3 : la famille de coup d'un bruitage, que la table joue à chaque coup résolu.
    assert items["track/absente"]["cues"] == ["hit"] and items["track/essai"]["cues"] == []
    filtered = client.get("/api/v1/library?ambiance=taverne&kind=sfx", headers=headers(key)).json()["items"]
    assert [t["id"] for t in filtered] == ["track/absente"]
    assert client.get("/api/v1/library?ambiance=disco", headers=headers(key)).status_code == 422


def test_rest_serves_audio_of_available_tracks_only(rest):
    client, key, content = rest
    audio = client.get("/api/v1/library/tracks/essai/audio", headers=headers(key))
    assert audio.status_code == 200 and audio.content == content and audio.headers["content-type"] == "audio/mpeg"
    assert client.get("/api/v1/library/tracks/absente/audio", headers=headers(key)).status_code == 404
    assert client.get("/api/v1/library/tracks/inconnue/audio", headers=headers(key)).status_code == 404
    assert client.get("/api/v1/library/tracks/essai/audio").status_code == 401
    assert client.get("/api/v1/library").status_code == 401
