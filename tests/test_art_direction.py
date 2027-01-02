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

    async def __call__(self, universe_ref, campaign_ref, subject_ref=None):
        self.calls.append((universe_ref, campaign_ref) + ((subject_ref,) if subject_ref else ()))
        if isinstance(self.value, Exception):
            raise self.value
        if callable(self.value):
            return fiche(self.value(subject_ref))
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


# --- Lot 3 : précision de style par élément (DAU-12, §7) ------------------------------------------------------------

SCAR = {"element_id": "npc/keeper", "mode": "complete", "revision": 2,
        "text": {"fr": "Cicatrice en croix sur la joue", "en": "Cross-shaped scar on the cheek"}}
EMPTY = GOTHIC | {"status": "none", "revision": None, "images": {"style": None, "references": [], "palette": [], "avoid": None}}


def precise(sheet=GOTHIC, **changes):
    return sheet | {"precision": SCAR | changes}


def test_a_complete_precision_adds_to_the_sheet_and_a_replacing_one_takes_its_place():
    assert apply(art=fiche(precise())) == ("Art direction: Dark engraving, mist. Color palette: #112233, #aabbcc. "
                                           "Avoid: Couleurs vives. Subject style: Cross-shaped scar on the cheek. "
                                           "An old lighthouse keeper")
    replaced = apply(art=fiche(precise(mode="replace")))
    assert replaced == "Subject style: Cross-shaped scar on the cheek. An old lighthouse keeper"
    # Cartes : le type de vue de la charte reste, même quand la précision remplace la fiche (DAU-6).
    view = apply(type="map", style_id="style/world-map", art=fiche(precise(mode="replace"))).lower()
    assert "oblique aerial view" in view and "cross-shaped scar" in view and "dark engraving" not in view


def test_a_precision_applies_even_without_a_sheet():
    """Fiche vide : `complete` s'ajoute à la charte, `replace` prend la place de son rendu."""
    charter = apply(style_id="style/fantasy")
    completed = apply(style_id="style/fantasy", art=fiche(precise(EMPTY)))
    assert completed == "Fantasy illustration, painterly lighting. Subject style: Cross-shaped scar on the cheek. " \
                        "An old lighthouse keeper" and completed != charter
    assert apply(style_id="style/fantasy", art=fiche(precise(EMPTY, mode="replace"))) == \
        "Subject style: Cross-shaped scar on the cheek. An old lighthouse keeper"
    assert apply(art=fiche(precise(EMPTY))) == "Subject style: Cross-shaped scar on the cheek. An old lighthouse keeper"


@pytest.mark.parametrize("wrong", [{"mode": "merge"}, {"revision": "2"}, {"revision": None}, {"text": {"fr": "  "}},
                                   {"text": "x"}, {"text": {"fr": "x" * 2001}}])
def test_an_invalid_precision_leaves_the_sheet_or_the_charter(wrong):
    """§7 Repli : la précision invalide est ignorée, la fiche (ou la charte) s'applique seule."""
    assert apply(art=fiche(precise(**wrong))) == apply(art=fiche(GOTHIC))
    assert fiche(precise(EMPTY, **wrong)) is None
    assert fiche(GOTHIC | {"precision": None}) == fiche(GOTHIC)


def test_the_used_part_keeps_the_precision_version_and_fingerprint_never_its_text():
    used = fiche(precise()).used()
    assert used["precision"]["revision"] == 2 and used["precision"]["mode"] == "complete"
    assert "scar" not in json.dumps(used).lower() and "Cicatrice" not in json.dumps(used)
    assert fiche(precise(text={"en": "Other"})).used()["precision"]["sha256"] != used["precision"]["sha256"]
    assert fiche(GOTHIC).used() == {key: value for key, value in used.items() if key != "precision"}
    assert set(fiche(GOTHIC).used()) == {"revision", "source", "images_sha256"}  # forme du lot 1, inchangée


def keeper_only(subject_ref):
    return precise() if subject_ref == "codex:npc/keeper" else GOTHIC


def test_a_precision_on_one_npc_changes_only_its_rendering(media):
    """Critère 2 : deux PNJ du même univers, un seul avec précision ; seule sa consigne la contient."""
    client, key, reader = media
    reader.value = keeper_only
    keeper = submit(client, key, subject_ref="codex:npc/keeper")
    sailor = submit(client, key, subject_ref="codex:npc/sailor",
                    image={"type": "portrait", "prompt": "An old lighthouse keeper", "width": 64, "height": 64})
    assert keeper.status_code == sailor.status_code == 202, keeper.text + sailor.text
    assert reader.calls == [(UNIVERSE, "campaign/alpha", "codex:npc/keeper"), (UNIVERSE, "campaign/alpha", "codex:npc/sailor")]
    first, second = stored(client, keeper.json()["id"]), stored(client, sailor.json()["id"])
    assert "Cross-shaped scar" in first["image"]["prompt"] and "scar" not in second["image"]["prompt"].lower()
    assert first["image"]["prompt"].replace("Subject style: Cross-shaped scar on the cheek. ", "") == second["image"]["prompt"]
    assert first["art_direction"]["precision"]["revision"] == 2 and "precision" not in second["art_direction"]
    assert "subject_ref" not in first and "subject_ref" not in second


def test_without_a_precision_the_fingerprint_is_the_one_before_the_lot(media):
    """Critère 4 : sans `subject_ref`, ou sans précision pour l'élément, même payload et même job qu'avant le lot."""
    client, key, reader = media
    plain = submit(client, key)
    assert reader.calls == [(UNIVERSE, "campaign/alpha")]  # l'appel du lot 1, sans subject_ref
    request = stored(client, plain.json()["id"])
    assert "subject_ref" not in request and set(request["art_direction"]) == {"revision", "source", "images_sha256"}
    assert submit(client, key, subject_ref="codex:npc/sailor").json()["id"] == plain.json()["id"]
    reader.value = keeper_only
    precise_job = submit(client, key, subject_ref="codex:npc/keeper").json()["id"]
    assert precise_job != plain.json()["id"]
    reader.value = lambda subject_ref: precise(revision=3, text={"en": "Burnt hands"})
    assert submit(client, key, subject_ref="codex:npc/keeper").json()["id"] != precise_job  # nouvelle précision : nouveau job


@pytest.mark.parametrize("failure", [None, RuntimeError("codex down")])
def test_an_unreachable_codex_or_unknown_element_keeps_the_generation_going(media, failure):
    client, key, reader = media
    reader.value = failure
    response = submit(client, key, style_id="style/fantasy", subject_ref="codex:npc/missing")
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert request["image"]["prompt"] == "Fantasy illustration, painterly lighting. An old lighthouse keeper"
    assert "art_direction" not in request


@pytest.mark.parametrize("mode", ["complete", "replace"])
def test_a_precision_that_would_overflow_the_prompt_leaves_the_sheet_alone(media, mode):
    client, key, reader = media
    reader.value = precise(text={"en": "y" * 2000}, mode=mode)
    prompt = "x" * 9800
    response = submit(client, key, subject_ref="codex:npc/keeper",
                      image={"type": "portrait", "prompt": prompt, "width": 64, "height": 64})
    assert response.status_code == 202, response.text
    request = stored(client, response.json()["id"])
    assert request["image"]["prompt"].startswith("Art direction: Dark engraving") and "yyy" not in request["image"]["prompt"]
    assert "precision" not in request["art_direction"]


@pytest.mark.parametrize("subject", ["codex:faction/guild", "npc/keeper", "codex:npc/../x", "x" * 301])
def test_a_malformed_subject_is_refused(media, subject):
    client, key, reader = media
    assert submit(client, key, subject_ref=subject).status_code == 422 and reader.calls == []


def test_a_subject_is_for_images_only(media):
    client, key, _ = media
    speech = {"speech": {"text": "Bonjour", "lang": "fr", "format": "wav"}, "subject_ref": "codex:npc/keeper",
              "campaign_ref": "campaign/alpha", "universe_ref": UNIVERSE, "provider": "fake-speech"}
    assert client.post("/api/v1/speech", json=speech, headers=headers(key, role="gm", scope="media:generate")).status_code == 422


def test_no_asset_view_carries_the_precision(media):
    """Critère 3 : ni le texte ni l'existence d'une précision seule ne sortent dans une vue de job ou d'asset."""
    client, key, reader = media
    reader.value = precise(EMPTY)
    response = submit(client, key, subject_ref="codex:npc/keeper")
    asyncio.run(client.app.state.queue.run_one())
    gm = headers(key, role="gm")
    job = client.get(response.headers["location"], headers=gm)
    asset_id = job.json()["asset_ids"][0].removeprefix("asset/")
    asset = client.get(f"/api/v1/assets/{asset_id}", headers=gm)
    assert asset.status_code == 200 and asset.json()["art_direction"] is None
    for seen in (job.text, asset.text, client.get("/api/v1/assets", headers=gm).text):
        assert "scar" not in seen.lower() and "Cicatrice" not in seen and "precision" not in seen


def test_the_codex_client_asks_for_the_subject_precision(tmp_path):
    stack = Stack(body=precise())
    reader = reader_for(tmp_path, stack)
    art = asyncio.run(reader(UNIVERSE, None, "codex:npc/keeper"))
    assert art.precision.text == "Cross-shaped scar on the cheek" and art.precision.mode == "complete"
    assert stack.reads[0].url.params["subject_ref"] == "codex:npc/keeper"
    asyncio.run(reader(UNIVERSE, "campaign/alpha", "codex:faction/x"))  # pas un élément à précision : non transmis
    assert "subject_ref" not in stack.reads[1].url.params and stack.reads[1].url.params["campaign_ref"] == "campaign/alpha"


def test_a_player_never_gets_a_precision(media):
    """§7 : un joueur peut générer une image de campagne ; il n'y lit jamais la précision d'un élément, et l'empreinte
    de son job ne trahit pas qu'elle existe."""
    client, key, reader = media
    reader.value = keeper_only
    player = headers(key, role="player", scope="media:generate")
    body = {"image": {"type": "portrait", "prompt": "An old lighthouse keeper", "width": 64, "height": 64},
            "campaign_ref": "campaign/alpha", "universe_ref": UNIVERSE, "provider": "fake-image"}
    plain = client.post("/api/v1/images", json=body, headers=player)
    aimed = client.post("/api/v1/images", json=body | {"subject_ref": "codex:npc/keeper"}, headers=player)
    assert plain.status_code == aimed.status_code == 202, aimed.text
    assert aimed.json()["id"] == plain.json()["id"] and reader.calls == [(UNIVERSE, "campaign/alpha")] * 2
    assert "scar" not in stored(client, aimed.json()["id"])["image"]["prompt"].lower()


# ---- Lot 4 (DAU-13 à DAU-15, §7 Coût et charge GPU) : révisions par image pour le codex, regénération en arrière-plan ----
def codex_headers(key, sub="service/codex", scope="media:read"):
    return headers(key, sub=sub, token_use="service", roles=["service"], campaigns={}, scope=scope)


def made(client, key, **changes):
    response = submit(client, key, **changes)
    assert response.status_code == 202, response.text
    asyncio.run(client.app.state.queue.run_one())
    job = client.get(response.headers["location"], headers=headers(key, role="gm")).json()
    return job["asset_ids"][0]


def test_the_codex_reads_the_sheet_revision_of_each_image_of_its_universe(media):
    client, key, reader = media
    gothic = made(client, key)
    reader.value = lambda subject: GOTHIC | ({"precision": {"element_id": "npc/keeper", "mode": "complete", "revision": 2,
                                                             "text": {"fr": "Cicatrice secrète"}}} if subject else {})
    precise = made(client, key, subject_ref="codex:npc/keeper", image={"type": "portrait", "prompt": "Keeper",
                                                                        "width": 64, "height": 64})
    reader.value = None
    charter = made(client, key, image={"type": "portrait", "prompt": "No sheet", "width": 64, "height": 64})
    elsewhere = made(client, key, universe_ref="codex:universe/autre",
                     image={"type": "portrait", "prompt": "Elsewhere", "width": 64, "height": 64})
    unknown = "asset/00000000-0000-4000-8000-000000000000"
    body = {"universe_ref": UNIVERSE, "asset_ids": [gothic, precise, charter, elsewhere, unknown]}
    response = client.post("/api/v1/assets/art-directions", json=body, headers=codex_headers(key))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"items": {
        gothic: {"revision": 3, "source": "universe", "precision_revision": None},
        precise: {"revision": 3, "source": "universe", "precision_revision": 2},
        charter: None}}  # autre univers et inconnu : absents
    assert "Cicatrice" not in response.text and "engraving" not in response.text.lower()
    # Réservée au codex : ni un MJ, ni un autre service, ni un codex sans media:read.
    for who in (headers(key, role="gm"), codex_headers(key, sub="service/table"), codex_headers(key, sub="service/gm-agents"),
                codex_headers(key, scope="media:generate")):
        assert client.post("/api/v1/assets/art-directions", json=body, headers=who).status_code == 403
    for wrong in ({**body, "asset_ids": ["asset/../x"]}, {**body, "universe_ref": "universe/brumes"},
                  {**body, "asset_ids": [unknown] * 501}, {**body, "extra": 1}):
        assert client.post("/api/v1/assets/art-directions", json=wrong, headers=codex_headers(key)).status_code == 422


class Activity:
    def __init__(self, free=True):
        self.value = free

    async def free(self):
        return self.value


class Gpu:
    def __init__(self):
        self.calls = []

    def __call__(self, request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(request.content)
        self.calls.append(body["prompt"])
        import io
        from PIL import Image
        output = io.BytesIO()
        Image.new("RGB", (body["width"], body["height"]), (9, 9, 9)).save(output, format="PNG")
        return httpx.Response(200, content=output.getvalue(), headers={"content-type": "image/png"})


@pytest.fixture
def gpu_queue(settings):  # noqa: F811
    from rpg_media.core.jobs import JobQueue
    from rpg_media.core.storage import AssetStore
    from rpg_media.providers.local_gpu import LocalImageProvider

    async def membership(principal, campaign):
        return principal["campaigns"].get(campaign) if campaign else "active"
    store, gpu, activity = AssetStore(settings), Gpu(), Activity()
    queue = JobQueue(store, {"local-image": LocalImageProvider(url="http://gpu:8090", transport=httpx.MockTransport(gpu))},
                     membership=membership, game_activity=activity)
    yield queue, gpu, activity
    store.close()


def restyled(prompt, **changes):
    from rpg_media.core.jobs import Generation
    return Generation(image={"type": "portrait", "prompt": prompt, "width": 1024, "height": 1024}, provider="local-image",
                      universe_ref=UNIVERSE, **changes)


PREPARER = {"sub": "service/gm-agents", "token_use": "service", "campaigns": {},
            "scope": ["media:read", "media:generate", "media:prepare"]}


def test_images_regenerated_after_a_style_change_wait_for_the_end_of_the_game(gpu_queue):
    """§7 : « Tout regénérer » passe par la file, après les autres images, et jamais pendant une partie sur le PC."""
    from rpg_media.core.jobs import JobError
    queue, gpu, activity = gpu_queue
    background = asyncio.run(queue.submit(restyled("Old keeper", priority="background"), PREPARER))
    assert background.priority < 0
    with pytest.raises(JobError, match="forbidden"):
        asyncio.run(queue.submit(restyled("Jump", priority="background"),
                                 {"sub": "user/alice", "token_use": "user", "campaigns": {}, "scope": ["media:generate"]}))
    activity.value = False  # partie en cours
    assert asyncio.run(queue.run_one()) is False and gpu.calls == []
    with Session(queue.store.engine) as session:
        assert session.get(Job, background.id).status == "queued"
    ordinary = asyncio.run(queue.submit(restyled("Harbor"), PREPARER))
    assert asyncio.run(queue.run_one()) is True and gpu.calls == ["Harbor"]  # l'image ordinaire passe, même en partie
    assert asyncio.run(queue.run_one()) is False  # la regénération attend encore (relecture de la partie différée)
    activity.value, queue.background_hold = True, 0.0  # partie finie
    assert asyncio.run(queue.run_one()) is True and gpu.calls == ["Harbor", "Old keeper"]
    with Session(queue.store.engine) as session:
        assert session.get(Job, background.id).status == "done" and session.get(Job, ordinary.id).status == "done"
