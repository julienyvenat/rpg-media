"""CDC « Murs, portes, vision et éclairage », lot 2 (MV-2) : murs et portes proposés sur une carte du codex.

Le serveur GPU est simulé : il rend les segments bruts qu'aurait rendus M-LSD (murs qui débordent sur les portes, lignes
de la grille, ligne fantôme en diagonale). Rien n'est enregistré dans rpg-media."""
import base64
import io
import json

import httpx
import pytest
from PIL import Image, ImageDraw
from sqlmodel import Session, select

from rpg_media.core.models import Asset, Job
from rpg_media.core.wall_detection import ANALYSIS_SIDE, DetectionError, prepare, propose_walls
from rpg_media.providers.local_gpu import LocalWallDetector
from .test_rest import rest  # noqa: F401
from .test_storage import headers, settings  # noqa: F401
from .test_universe_maps import UNIVERSE, active, codex

W, H, CELL = 600, 400, 20
# Murs (épaisseur 6 px) : contour, cloison verticale x=300 percée d'une porte (y 120-140), cloison y=200 percée de deux
# portes (x 100-120 et 420-440). Grille fine tous les 20 px, comme une battlemap générée.
WALLS = [((40, 40), (560, 40)), ((560, 40), (560, 360)), ((560, 360), (40, 360)), ((40, 360), (40, 40)),
         ((300, 40), (300, 120)), ((300, 140), (300, 200)),
         ((40, 200), (100, 200)), ((120, 200), (420, 200)), ((440, 200), (560, 200))]
DOORS = [((300, 120), (300, 140)), ((100, 200), (120, 200)), ((420, 200), (440, 200))]


def battlemap():
    picture = Image.new("RGB", (W, H), (40, 40, 40))
    draw = ImageDraw.Draw(picture)
    draw.rectangle((40, 40, 560, 360), fill=(196, 170, 130))
    for x in range(0, W, CELL):
        draw.line([(x, 0), (x, H)], fill=(150, 130, 100), width=1)
    for y in range(0, H, CELL):
        draw.line([(0, y), (W, y)], fill=(150, 130, 100), width=1)
    for a, b in WALLS:
        draw.line([a, b], fill=(20, 15, 10), width=6)
    output = io.BytesIO()
    picture.save(output, format="PNG")
    return output.getvalue()


# Ce que rend M-LSD : les deux faces des murs, des segments qui traversent les portes, la grille et des fantômes.
RAW = [[40, 37, 560, 37], [40, 43, 560, 43], [557, 40, 557, 360], [560, 360, 40, 360], [40, 360, 40, 40],
       [297, 40, 297, 200], [303, 40, 303, 200],             # cloison verticale lue d'un bloc, porte comprise
       [40, 197, 560, 197], [40, 203, 560, 203],             # cloison horizontale d'un bord à l'autre, portes comprises
       *[[x, 0, x, H] for x in range(0, W, CELL)],           # grille
       *[[0, y, W, y] for y in range(0, H, CELL)],
       [80, 80, 260, 180], [340, 240, 520, 340]]             # lignes fantômes dans les salles


def distance_to(segment, point):
    (x0, y0), (x1, y1) = segment
    dx, dy = x1 - x0, y1 - y0
    t = max(0.0, min(1.0, ((point[0] - x0) * dx + (point[1] - y0) * dy) / (dx * dx + dy * dy)))
    return ((x0 + t * dx - point[0]) ** 2 + (y0 + t * dy - point[1]) ** 2) ** 0.5


def pixels(element):
    c = element["c"]
    return (c[0] * W, c[1] * H), (c[2] * W, c[3] * H)


def test_proposal_keeps_walls_finds_doors_and_drops_grid_and_ghost_lines():
    image, width, height = prepare(battlemap())
    assert (width, height) == (W, H)
    proposal = propose_walls(image, RAW)
    walls = [e for e in proposal["walls"] if e["kind"] == "wall"]
    doors = [e for e in proposal["walls"] if e["kind"] == "door"]
    assert proposal["candidates"] == len(RAW)
    assert proposal["detected"] == {"walls": len(walls), "doors": len(doors)}
    # Chaque mur proposé longe un vrai mur ; les lignes de grille et les fantômes ont disparu.
    for wall in walls:
        for end in pixels(wall):
            assert min(distance_to(true, end) for true in WALLS) <= 8, wall
    # Chaque vrai mur est couvert ; les deux faces d'un mur ne donnent qu'un mur.
    for true in WALLS:
        assert any(all(distance_to(true, end) <= 8 for end in pixels(w))
                   and abs(distance_to(true, pixels(w)[0]) - distance_to(true, pixels(w)[1])) <= 8 for w in walls)
    assert len(walls) <= len(WALLS) + 2
    # Une porte proposée (fermée) dans chaque trou de la taille d'une porte, et nulle part ailleurs.
    assert len(doors) == len(DOORS)
    for door in doors:
        assert door["door"] == "closed" and set(door) == {"id", "kind", "c", "door"}
        middle = tuple((a + b) / 2 for a, b in zip(*pixels(door)))
        assert min(distance_to(true, middle) for true in DOORS) <= 6, door
    # Format du modèle des murs du codex (lot 0) : fractions, identifiants uniques.
    ids = [e["id"] for e in proposal["walls"]]
    assert len(set(ids)) == len(ids) and all(0 <= v <= 1 for e in proposal["walls"] for v in e["c"])


def test_proposal_without_lines_or_contrast_is_empty():
    image, _, _ = prepare(battlemap())
    assert propose_walls(image, [])["walls"] == []
    flat = io.BytesIO()
    Image.new("RGB", (300, 200), (128, 128, 128)).save(flat, format="PNG")
    assert propose_walls(flat.getvalue(), [[0, 100, 300, 100], [150, 0, 150, 200]])["walls"] == []


def test_prepare_bounds_the_analysed_image():
    big = io.BytesIO()
    Image.new("RGB", (4096, 1024), (1, 2, 3)).save(big, format="JPEG")
    image, width, height = prepare(big.getvalue())
    assert (width, height) == (ANALYSIS_SIDE, 512) and image.startswith(b"\x89PNG")
    gif = io.BytesIO()
    Image.new("RGB", (10, 10)).save(gif, format="GIF")
    for wrong in (b"not an image", gif.getvalue()):
        with pytest.raises(DetectionError):
            prepare(wrong)


class Gpu:
    """Serveur GPU simulé : GET /health, POST /walls -> segments bruts."""
    def __init__(self, up=True, busy=False, lines=None, models=("walls",)):
        self.up, self.busy, self.lines, self.calls = up, busy, RAW if lines is None else lines, []
        self.models = {name: "fake" for name in models}

    def __call__(self, request):
        if not self.up:
            raise httpx.ConnectError("down")
        self.calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "busy": self.busy, "models": self.models})
        body = json.loads(request.content)
        assert base64.b64decode(body["image"]).startswith(b"\x89PNG")
        return httpx.Response(200, json={"lines": self.lines})


def detection(image=None, owner="user/alice"):
    return {"owner_sub": owner, "universe_ref": UNIVERSE,
            "image_base64": base64.b64encode(image or battlemap()).decode()}


def test_codex_gets_a_proposal_and_nothing_is_stored(rest):
    client, key, _ = rest
    client.app.state.queue.membership = active()
    gpu = Gpu()
    client.app.state.wall_detector = LocalWallDetector(url="http://gpu:8090", transport=httpx.MockTransport(gpu))
    response = client.post("/api/v1/universe-maps/walls", json=detection(), headers=codex(key, "media:generate"))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["provider"] == "local-walls" and body["model"] == "m-lsd-large-512"
    assert (body["width"], body["height"]) == (W, H)
    assert body["detected"]["doors"] == 3 and body["detected"]["walls"] >= len(WALLS)
    assert gpu.calls == ["/health", "/walls"]
    with Session(client.app.state.store.engine) as session:
        assert session.exec(select(Job)).all() == [] and session.exec(select(Asset)).all() == []


def test_detection_is_reserved_to_the_codex_for_an_active_member(rest):
    client, key, _ = rest
    client.app.state.queue.membership = active({"user/bob": False})
    gpu = Gpu()
    client.app.state.wall_detector = LocalWallDetector(url="http://gpu:8090", transport=httpx.MockTransport(gpu))
    url = "/api/v1/universe-maps/walls"
    characters = headers(key, sub="service/characters", token_use="service", roles=["service"], campaigns={},
                         scope="media:generate")
    for auth in (characters, headers(key, scope="media:generate"), codex(key, "media:read")):
        assert client.post(url, json=detection(), headers=auth).status_code == 403
    assert client.post(url, json=detection(owner="user/bob"), headers=codex(key, "media:generate")).status_code == 404
    for wrong in (detection() | {"universe_ref": "campaign/alpha"}, detection() | {"image_base64": "!!!!"},
                  detection() | {"extra": 1}):
        assert client.post(url, json=wrong, headers=codex(key, "media:generate")).status_code == 422
    refused = client.post(url, json=detection(b"GIF89a not a map"), headers=codex(key, "media:generate"))
    assert refused.status_code == 422 and refused.json()["error"]["details"] == [{"code": "map_image_invalid"}]
    assert gpu.calls == ["/health"]  # seule l'image illisible a passé les droits ; rien n'est envoyé au GPU


@pytest.mark.parametrize("detector, code", [
    (None, "provider_unavailable"),                  # MEDIA_LOCAL_GPU_URL absent
    (Gpu(up=False), "provider_unavailable"),         # PC éteint
    (Gpu(busy=True), "provider_busy"),               # PC occupé par une voix ou une image
    (Gpu(models=("image",)), "provider_outdated"),   # serveur GPU d'avant le lot 2, sans /walls : à reconstruire
])
def test_detection_fails_cleanly_without_the_local_gpu(rest, detector, code):
    client, key, _ = rest
    client.app.state.queue.membership = active()
    client.app.state.wall_detector = (None if detector is None else
                                      LocalWallDetector(url="http://gpu:8090", transport=httpx.MockTransport(detector)))
    response = client.post("/api/v1/universe-maps/walls", json=detection(), headers=codex(key, "media:generate"))
    assert response.status_code == 503
    assert response.json()["error"]["details"] == [{"code": code}]
    if detector is not None and detector.up:
        assert detector.calls == ["/health"]  # occupé ou périmé : rien n'est envoyé au GPU


@pytest.mark.parametrize("lines", [[[0, 0, 1]], [[0, 0, 1, "x"]], [[0, 0, 1, float("nan")]], {"a": 1}])
def test_malformed_gpu_answer_is_rejected(rest, lines):
    client, key, _ = rest
    client.app.state.queue.membership = active()
    client.app.state.wall_detector = LocalWallDetector(url="http://gpu:8090", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"status": "ok", "busy": False, "models": {"walls": "m"}})
        if request.url.path == "/health"
        else httpx.Response(200, content=json.dumps({"lines": lines}).encode())))
    response = client.post("/api/v1/universe-maps/walls", json=detection(), headers=codex(key, "media:generate"))
    # Panne du PC, pas une erreur de la demande : 503, que le codex traduit en « service indisponible ».
    assert response.status_code == 503
    assert response.json()["error"]["details"] == [{"code": "provider_failed"}]


def test_one_detection_at_a_time(rest):
    """Clics répétés : une seule détection en cours (mémoire du NAS, file du PC) ; la suivante répond « occupé »."""
    import asyncio
    from rpg_media.core import universe_maps
    client, key, _ = rest
    client.app.state.queue.membership = active()
    gpu = Gpu()
    client.app.state.wall_detector = LocalWallDetector(url="http://gpu:8090", transport=httpx.MockTransport(gpu))
    asyncio.run(universe_maps._DETECTING.acquire())
    try:
        response = client.post("/api/v1/universe-maps/walls", json=detection(), headers=codex(key, "media:generate"))
    finally:
        universe_maps._DETECTING.release()
    assert response.status_code == 503 and response.json()["error"]["details"] == [{"code": "provider_busy"}]
    assert gpu.calls == []


def test_prepare_refuses_more_than_40_megapixels():
    huge = io.BytesIO()
    Image.new("1", (8000, 5001)).save(huge, format="PNG")  # 1 bit par pixel : petit fichier, 40 Mpx décodés
    with pytest.raises(DetectionError):
        prepare(huge.getvalue())


def test_a_long_slightly_tilted_wall_keeps_its_angle():
    """Un vrai mur incliné de 1,9° sur 1 900 px n'est pas redressé (ses extrémités bougeraient de 60 px)."""
    picture = Image.new("RGB", (2000, 400), (196, 170, 130))
    ImageDraw.Draw(picture).line([(50, 100), (1950, 163)], fill=(20, 15, 10), width=6)
    output = io.BytesIO()
    picture.save(output, format="PNG")
    image, width, height = prepare(output.getvalue())
    walls = propose_walls(image, [[50 * width / 2000, 100 * height / 400, 1950 * width / 2000, 163 * height / 400]])["walls"]
    assert len(walls) == 1
    x0, y0, x1, y1 = walls[0]["c"]
    assert abs(y0 * 400 - 100) <= 8 and abs(y1 * 400 - 163) <= 8, walls
