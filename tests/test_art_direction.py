"""Fiche « direction artistique » de l'univers appliquée aux images (CDC « Direction artistique par univers », lot 1 :
DAU-5, DAU-6, DAU-8, repli et sécurité du §7)."""
import asyncio
import json
from dataclasses import replace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlmodel import Session

from rpg_media.api.app import create_app
from rpg_media.core.art_direction import ArtDirection, CodexArtDirection, compose
from rpg_media.core.models import Job
from rpg_media.core.styles import StyleCatalog
from rpg_media.providers.images import ImageRequest
from .test_service_token import SECRET, secret_file
from .test_storage import headers, settings  # noqa: F401

UNIVERSE = "codex:universe/brumes"
GOTHIC = {"universe_id": "universe/brumes", "campaign_ref": None, "source": "universe", "status": "modified",
          "revision": 3, "images": {"style": {"fr": "Gravure sombre, brume", "en": "Dark engraving, mist"},
                                    "references": [], "palette": ["#112233", "#aabbcc"],
                                    "avoid": {"fr": "Couleurs vives", "en": None}}}
NEON = GOTHIC | {"revision": 1, "images": {"style": {"en": "Neon cyberpunk, glossy chrome"}, "references": [],
                                           "palette": ["#00ffee"], "avoid": None}}


def fiche(value):
    return ArtDirection.read(value)


def apply(type="portrait", style_id=None, art=None, prompt="An old lighthouse keeper"):
    size = {"grid": {"columns": 2, "rows": 2, "cell_size_px": 32}} if type == "battlemap" else {}
    request = ImageRequest(type=type, prompt=prompt, width=64, height=64, **size)
    return StyleCatalog().apply(request, style_id, UNIVERSE, art)[0].prompt


def test_the_sheet_replaces_the_fixed_style():
    """DAU-5 : style, palette et éléments à éviter entrent dans la consigne, à la place du style fixe."""
    prompt = apply(art=fiche(GOTHIC))
    assert prompt == ("Art direction: Dark engraving, mist. Color palette: #112233, #aabbcc. Avoid: Couleurs vives. "
                      "An old lighthouse keeper")
    chosen = apply(style_id="style/fantasy", art=fiche(GOTHIC))
    assert "Fantasy illustration" not in chosen and chosen == prompt
    assert apply(style_id="style/fantasy") == "Fantasy illustration, painterly lighting. An old lighthouse keeper"


def test_opposite_sheets_differ_and_one_sheet_stays_consistent():
    gothic, neon = fiche(GOTHIC), fiche(NEON)
    assert apply(art=gothic) != apply(art=neon)
    first, second = apply(art=gothic), apply(type="scene", art=gothic, prompt="A misty harbour")
    assert first.removesuffix("An old lighthouse keeper") == second.removesuffix("A misty harbour")


@pytest.mark.parametrize("type,style_id,view", [
    ("map", "style/world-map", "oblique aerial view"), ("map", "style/place-map", "top-down view"),
    ("battlemap", None, "top-down view"), ("scene", "style/tactical", "orthographic top-down map")])
def test_maps_keep_their_view_and_only_change_their_rendering(type, style_id, view):
    """DAU-6 : le type de vue de la charte reste, sans texte ni grille ; le rendu peint vient de la fiche."""
    prompt = apply(type=type, style_id=style_id, art=fiche(GOTHIC)).lower()
    assert view in prompt and "no text" in prompt and "no grid" in prompt and "dark engraving, mist" in prompt
    assert "painted" not in prompt and "dramatic lighting" not in prompt


@pytest.mark.parametrize("value", [
    None, GOTHIC | {"status": "none", "revision": None, "images": {"style": None, "references": [], "palette": [],
                                                                   "avoid": None}},
    GOTHIC | {"images": {"style": {"fr": "  "}}}, GOTHIC | {"revision": "3"}, GOTHIC | {"images": "x"},
    GOTHIC | {"images": {**GOTHIC["images"], "palette": ["red"]}}, {"detail": "not found"}, []])
def test_an_empty_or_invalid_sheet_leaves_the_common_charter(value):
    """§7 Repli : la charte s'applique telle quelle."""
    art = fiche(value)
    assert art is None
    assert apply(style_id="style/fantasy", art=art) == apply(style_id="style/fantasy")
    assert apply(type="map", style_id="style/world-map", art=art) == apply(type="map", style_id="style/world-map")


def test_french_text_is_used_when_english_is_missing():
    assert compose(fiche(GOTHIC)).endswith("Avoid: Couleurs vives.")
    assert "\n" not in compose(fiche(GOTHIC | {"images": {"style": {"en": "Dark\n\nengraving  "}}}))


# --- Soumission : lecture à chaque génération, version gardée, rien pour les joueurs ---------------------------------

class Reader:
    def __init__(self, value=GOTHIC):
        self.value, self.calls = value, []

    async def __call__(self, universe_ref, campaign_ref):
        self.calls.append((universe_ref, campaign_ref))
        if isinstance(self.value, Exception):
            raise self.value
        return fiche(self.value)


@pytest.fixture
def media(settings, tmp_path):  # noqa: F811
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))

    async def membership(principal, campaign):
        return principal["campaigns"].get(campaign) if campaign else "active"
    reader = Reader()
    app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=path),
                     membership=membership, run_worker=False, art_directions=reader)
    with TestClient(app) as client:
        yield client, key, reader


def submit(client, key, **changes):
    body = {"image": {"type": "portrait", "prompt": "An old lighthouse keeper", "width": 64, "height": 64},
            "campaign_ref": "campaign/alpha", "universe_ref": UNIVERSE, "provider": "fake-image", **changes}
    return client.post("/api/v1/images", json=body, headers=headers(key, role="gm", scope="media:generate"))


def stored(client, ident):
    with Session(client.app.state.store.engine) as session:
        return session.get(Job, ident).request


def test_each_generation_reads_the_sheet_and_keeps_its_version(media):
    """DAU-5 et DAU-8 : la fiche est lue à chaque génération ; le média garde sa version, pas son texte."""
    client, key, reader = media
    first = submit(client, key)
    assert first.status_code == 202, first.text
    request = stored(client, first.json()["id"])
    assert reader.calls == [(UNIVERSE, "campaign/alpha")]
    assert request["image"]["prompt"].startswith("Art direction: Dark engraving, mist.")
    assert request["input_prompt"] == "An old lighthouse keeper"
    assert request["art_direction"]["revision"] == 3 and request["art_direction"]["source"] == "universe"
    assert submit(client, key).json()["id"] == first.json()["id"]  # même fiche : même job
    reader.value = GOTHIC | {"revision": 4, "images": {**GOTHIC["images"], "palette": ["#334455"]}}
    changed = submit(client, key).json()["id"]
    assert changed != first.json()["id"] and stored(client, changed)["art_direction"]["revision"] == 4
    asyncio.run(client.app.state.queue.run_one())
    gm = headers(key, role="gm")
    job = client.get(first.headers["location"], headers=gm)
    assert job.status_code == 200, job.text
    asset_id = job.json()["asset_ids"][0].removeprefix("asset/")
    asset = client.get(f"/api/v1/assets/{asset_id}", headers=gm)
    assert asset.status_code == 200 and asset.json()["art_direction"] == {"revision": 3, "source": "universe"}
    # §7 Sécurité : le texte de la fiche n'est dans aucune vue, ni du job ni de l'asset, même pour le MJ ; un joueur
    # n'en voit qu'une partie (l'asset seulement, une fois révélé).
    for seen in (job.text, asset.text):
        assert "engraving" not in seen.lower() and "Couleurs" not in seen and "#112233" not in seen


@pytest.mark.parametrize("failure", [None, RuntimeError("codex down")])
def test_without_a_sheet_the_charter_applies_and_generation_goes_on(media, failure):
    client, key, reader = media
    reader.value = failure
    response = submit(client, key, style_id="style/fantasy")
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert request["image"]["prompt"] == "Fantasy illustration, painterly lighting. An old lighthouse keeper"
    assert "art_direction" not in request  # même empreinte qu'avant le lot : les jobs déjà faits restent en cache


def test_only_images_of_a_universe_read_the_sheet(media):
    client, key, reader = media
    assert submit(client, key, universe_ref=None).status_code == 202
    speech = {"speech": {"text": "Bonjour", "lang": "fr", "format": "wav"},
              "campaign_ref": "campaign/alpha", "universe_ref": UNIVERSE, "provider": "fake-speech"}
    response = client.post("/api/v1/speech", json=speech, headers=headers(key, role="gm", scope="media:generate"))
    assert response.status_code == 202, response.text
    assert reader.calls == []


# --- Client du codex ------------------------------------------------------------------------------------------------

class Stack:
    """Hub (jeton de service) et codex simulés, avec les vrais chemins."""

    def __init__(self, status=200, body=None):
        self.status, self.body, self.tokens, self.reads = status, body if body is not None else GOTHIC, [], []

    def __call__(self, request):
        if request.url.path == "/api/v1/auth/service-token":
            self.tokens.append(json.loads(request.content))
            return httpx.Response(200, json={"access_token": "JWT-CODEX", "token_type": "Bearer", "expires_in": 300})
        self.reads.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return httpx.Response(self.status, json=self.body)


def reader_for(tmp_path, stack, origin="https://codex.test"):
    secret = secret_file(tmp_path)
    return CodexArtDirection(origin, "https://hub.test", secret, transport=httpx.MockTransport(stack))


def test_the_codex_client_reads_the_images_part_with_a_codex_token(tmp_path):
    stack = Stack()
    reader = reader_for(tmp_path, stack)
    art = asyncio.run(reader(UNIVERSE, "campaign/alpha"))
    assert art.revision == 3 and art.source == "universe" and art.style == "Dark engraving, mist"
    assert stack.tokens == [{"service": "media", "secret": SECRET, "audience": "rpg-codex", "scopes": ["codex:read"]}]
    read = stack.reads[0]
    assert str(read.url) == "https://codex.test/api/v1/universes/brumes/art-direction/generation?campaign_ref=campaign%2Falpha"
    assert read.headers["authorization"] == "Bearer JWT-CODEX"
    asyncio.run(reader(UNIVERSE, None))
    assert stack.reads[1].url.query == b""


@pytest.mark.parametrize("stack", [Stack(status=404), Stack(status=500), Stack(body=["x"]),
                                   Stack(body=httpx.ConnectError("down"))])
def test_any_codex_failure_means_no_sheet(tmp_path, stack):
    assert asyncio.run(reader_for(tmp_path, stack)(UNIVERSE, None)) is None


def test_no_codex_call_without_a_valid_universe(tmp_path):
    stack = Stack()
    reader = reader_for(tmp_path, stack)
    for universe in ("codex:universe/../x", "universe/brumes", None):
        assert asyncio.run(reader(universe, None)) is None
    assert stack.reads == [] and stack.tokens == []


def test_a_missing_hub_grant_means_no_sheet(tmp_path):
    def hub(request):
        return httpx.Response(403, json={"detail": "forbidden"})
    secret = secret_file(tmp_path)
    reader = CodexArtDirection("https://codex.test", "https://hub.test", secret, transport=httpx.MockTransport(hub))
    assert asyncio.run(reader(UNIVERSE, None)) is None


def test_without_codex_origin_or_hub_secret_nothing_is_read(monkeypatch, tmp_path):
    from rpg_media.core.art_direction import no_art_direction
    monkeypatch.delenv("MEDIA_CODEX_ORIGIN", raising=False)
    monkeypatch.setenv("MEDIA_HUB_SECRET_FILE", str(secret_file(tmp_path)))
    assert CodexArtDirection.from_env() is no_art_direction
    monkeypatch.setenv("MEDIA_CODEX_ORIGIN", "https://codex.test")
    monkeypatch.delenv("MEDIA_HUB_SECRET_FILE")
    assert CodexArtDirection.from_env() is no_art_direction


@pytest.mark.parametrize("codex,development", [
    ("http://codex.test", True), ("http://127.0.0.1:8002", False), ("https://codex.test/api", False),
    ("https://user@codex.test", False), ("ftp://codex.test", True)])
def test_codex_origin_is_https_or_local_http_in_development(tmp_path, codex, development):
    with pytest.raises(ValueError):
        CodexArtDirection(codex, "https://hub.test", secret_file(tmp_path), development=development)
    assert CodexArtDirection("http://127.0.0.1:8002/", "http://localhost:1", secret_file(tmp_path), development=True).origin \
        == "http://127.0.0.1:8002"


def test_a_member_without_campaign_never_gets_a_universe_sheet(media):
    """Revue : sans campagne, un compte quelconque n'a aucun lien prouvé avec l'univers ; la fiche n'est pas lue et
    l'asset ne trahit ni son existence ni sa révision. Avec une campagne, media a vérifié l'appartenance et le codex
    vérifie que la campagne est liée à l'univers (sinon `not_found`, donc la charte)."""
    client, key, reader = media
    response = submit(client, key, campaign_ref=None)
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert reader.calls == [] and "art_direction" not in request
    assert request["image"]["prompt"] == "An old lighthouse keeper"


def test_a_sheet_that_would_overflow_the_prompt_leaves_the_charter(media):
    """Revue : une demande que la charte accepte n'échoue jamais à cause de la fiche (§7)."""
    client, key, _ = media
    long = "x" * 9950
    response = submit(client, key, image={"type": "portrait", "prompt": long, "width": 64, "height": 64})
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert request["image"]["prompt"] == long and "art_direction" not in request


def test_a_world_map_asked_by_the_codex_for_its_creator_follows_the_sheet(media, monkeypatch):
    """Seconde revue : les cartes du créateur passent par le codex (/universe-maps/jobs), soumises au nom du membre
    avec `service/codex` pour délégant et sans campagne ; le codex a vérifié ses droits sur l'univers."""
    from .test_character_portrait_contract import free_provider
    from .test_universe_maps import active, body, codex
    client, key, reader = media
    client.app.state.queue.membership = active()
    free_provider(client, monkeypatch)
    response = client.post("/api/v1/universe-maps/jobs", json=body(), headers=codex(key, "media:generate"))
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert reader.calls == [(body()["universe_ref"], None)] and request["art_direction"]["revision"] == 3
    assert "oblique aerial view" in request["image"]["prompt"] and "Dark engraving" in request["image"]["prompt"]


def test_an_item_image_follows_the_sheet_like_the_other_types(media):
    """Lot 2 (planche de référence, DAU-6) : un objet est une image `item`, carrée, qui suit la fiche de l'univers."""
    from rpg_media.core.styles import FORMATS
    assert FORMATS["item"] == (1024, 1024)
    assert apply(type="item", art=fiche(GOTHIC), prompt="A brass lantern").removesuffix("A brass lantern") == \
        apply(art=fiche(GOTHIC)).removesuffix("An old lighthouse keeper")
    client, key, _ = media
    image = {"type": "item", "prompt": "A brass lantern", "width": 64, "height": 64}
    response = submit(client, key, image=image)
    assert response.status_code == 202, response.text
    assert stored(client, response.json()["id"])["image"]["prompt"].startswith("Art direction: Dark engraving, mist.")
    asyncio.run(client.app.state.queue.run_one())
    gm = headers(key, role="gm")
    asset_id = client.get(response.headers["location"], headers=gm).json()["asset_ids"][0].removeprefix("asset/")
    asset = client.get(f"/api/v1/assets/{asset_id}", headers=gm).json()
    assert (asset["type"], asset["art_direction"]) == ("item", {"revision": 3, "source": "universe"})
    listed = client.get("/api/v1/assets", params={"type": "item"}, headers=gm)
    assert listed.status_code == 200 and [row["id"] for row in listed.json()["items"]] == [asset["id"]]
