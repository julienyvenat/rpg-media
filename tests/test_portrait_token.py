"""Jeton détouré d'un portrait confirmé (CDC Identité visuelle et sonore des PNJ v1.2, ID-12).

rpg-codex demande, à la confirmation d'un portrait, sa version sans fond ; rpg-media la fait faire par le serveur GPU
local (rembg) et la garde comme asset de préparation de l'univers, dérivé du portrait.
"""
import io
from uuid import uuid4

from PIL import Image
import pytest

from rpg_media.providers.images import ProviderError
from .test_gpu_worker import cutout_png
from .test_preparation import UNIVERSE, rest, service, upload  # noqa: F401 (fixture rest)
from .test_storage import headers

CODEX = ["media:read", "media:prepare"]


class FakeCutout:
    """Le contrat de LocalCutout, sans serveur : état, modèle et détourage."""
    name = "local-cutout"

    def __init__(self, state="ready", result=None, fail=False):
        self.calls, self._state, self.result, self.fail = [], state, result, fail

    async def state(self):
        return self._state

    async def model(self):
        return "isnet-general-use"

    async def cutout(self, image):
        self.calls.append(image)
        if self.fail:
            raise ProviderError("provider_unavailable")
        return self.result(image) if self.result else cutout_png(image)


def portrait(client, codex, size=(64, 96)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 120, 60)).save(buffer, format="PNG")
    response = upload(client, codex, content=buffer.getvalue(), title="Thalgrim")
    assert response.status_code == 201
    return response.json()["asset_ref"].removeprefix("media:asset/")


def token(client, auth, ident):
    return client.post(f"/api/v1/preparation-assets/{ident}/token", headers=auth)


def test_confirmed_portrait_gives_a_transparent_token(rest):
    """ID-12 : la version sans fond est un PNG transparent de même taille, rattaché à l'univers, jamais à une campagne."""
    client, key = rest
    cutter = client.app.state.cutout = FakeCutout()
    codex = service(key, "service/codex", CODEX)
    source = portrait(client, codex)
    response = token(client, codex, source)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["asset_ref"].startswith("media:asset/") and body["mime"] == "image/png"
    assert body["model"] == "isnet-general-use" and body["token_of"] == "media:asset/" + source
    ident = body["asset_ref"].removeprefix("media:asset/")
    view = client.get(f"/api/v1/assets/{ident}", headers=codex).json()
    assert view["type"] == "portrait" and view["campaign_ref"] is None and view["universe_ref"] == UNIVERSE
    assert view["provider"] == "local-cutout" and float(view["cost_amount"]) == 0
    picture = Image.open(io.BytesIO(client.get(f"/api/v1/assets/{ident}/file", headers=codex).content))
    assert picture.format == "PNG" and picture.mode == "RGBA" and picture.size == (64, 96)
    assert picture.getpixel((0, 0))[3] == 0 and picture.getpixel((32, 48))[3] == 255
    # Le serveur reçoit le portrait en PNG ; une deuxième demande rend le même jeton sans redétourer.
    assert len(cutter.calls) == 1 and cutter.calls[0].startswith(b"\x89PNG")
    assert token(client, codex, source).json()["asset_ref"] == body["asset_ref"] and len(cutter.calls) == 1
    # Comme le portrait : rien pour un MJ ni un joueur de campagne en direct.
    assert client.get(f"/api/v1/assets/{ident}", headers=headers(key, role="gm")).status_code == 404


def test_jpeg_portrait_is_sent_as_png(rest):
    client, key = rest
    cutter = client.app.state.cutout = FakeCutout()
    codex = service(key, "service/codex", CODEX)
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), "green").save(buffer, format="JPEG")
    source = upload(client, codex, content=buffer.getvalue(), mime="image/jpeg").json()["asset_ref"].removeprefix("media:asset/")
    assert token(client, codex, source).status_code == 201 and cutter.calls[0].startswith(b"\x89PNG")


@pytest.mark.parametrize("cutter,reason", [
    (None, "cutout_unavailable"),
    (FakeCutout(state="unavailable"), "cutout_unavailable"),
    (FakeCutout(state="outdated"), "cutout_outdated"),
    (FakeCutout(fail=True), "cutout_failed"),
])
def test_no_token_without_a_working_local_server(rest, cutter, reason):
    """Pas de repli payant : PC éteint ou serveur à reconstruire, le portrait reste sans jeton et rien n'est créé."""
    client, key = rest
    client.app.state.cutout = cutter
    codex = service(key, "service/codex", CODEX)
    source = portrait(client, codex)
    response = token(client, codex, source)
    assert response.status_code == 503 and reason in response.text
    from sqlmodel import Session, select
    from rpg_media.core.models import Asset
    with Session(client.app.state.store.engine) as db:
        assert db.exec(select(Asset).where(Asset.provider == "local-cutout")).all() == []


@pytest.mark.parametrize("result", [
    lambda image: b"not a png",
    lambda image: cutout_png(_png((10, 10))),  # autre taille que le portrait
    lambda image: _png((64, 96)),  # même taille mais opaque : rien n'a été détouré
])
def test_invalid_cutout_is_refused(rest, result):
    client, key = rest
    client.app.state.cutout = FakeCutout(result=result)
    codex = service(key, "service/codex", CODEX)
    response = token(client, codex, portrait(client, codex))
    assert response.status_code == 502 and "cutout_invalid" in response.text


def test_token_needs_the_preparation_scope_and_a_readable_portrait(rest):
    client, key = rest
    client.app.state.cutout = FakeCutout()
    codex = service(key, "service/codex", CODEX)
    source = portrait(client, codex)
    for auth in (headers(key, role="gm", scope="media:prepare"), service(key, scope=["media:read", "media:generate"])):
        assert token(client, auth, source).status_code == 403
    assert token(client, codex, str(uuid4())).status_code == 404
    # Un son de préparation n'a pas de jeton.
    from rpg_media.providers.sound_banks import tone
    voice = upload(client, codex, kind="voice", content=tone("voice"), mime="audio/wav").json()["asset_ref"]
    assert token(client, codex, voice.removeprefix("media:asset/")).status_code == 422


def _png(size):
    buffer = io.BytesIO()
    Image.new("RGB", size, "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_a_campaign_image_never_becomes_a_universe_token(rest):
    """Un service de préparation qui serait aussi MJ d'une campagne ne détoure pas une image de cette campagne."""
    from decimal import Decimal
    client, key = rest
    cutter = client.app.state.cutout = FakeCutout()
    asset = client.app.state.store.create(_png((64, 96)), type="portrait", mime="image/png", request_fingerprint="x",
                                          universe_ref=UNIVERSE, campaign_ref="campaign/alpha", owner_sub="user/gm",
                                          provider="upload", cost_amount=Decimal("0"))
    import time
    import jwt
    now = int(time.time())
    claims = {"iss": "urn:rpg:dev:local", "aud": "rpg-media", "sub": "service/codex", "roles": ["service"],
              "token_use": "service", "campaigns": {"campaign/alpha": "gm"}, "scope": CODEX, "jti": str(uuid4()),
              "iat": now, "nbf": now, "exp": now + 300}
    both = {"Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key", "typ": "at+jwt"})}
    ident = asset.id.removeprefix("asset/")
    assert client.get(f"/api/v1/assets/{ident}", headers=both).status_code == 200  # lisible au titre du rôle de MJ
    assert token(client, both, ident).status_code == 404 and cutter.calls == []
