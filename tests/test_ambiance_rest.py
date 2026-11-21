import asyncio
from dataclasses import replace
import json

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import jwt
import pytest

from rpg_media.api.app import create_app
from .test_storage import headers, settings

BASE = "/api/v1/campaigns/alpha/ambiance"


@pytest.fixture
def rest(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_AMBIANCE_SOUND_BASE_URL", "https://sons.example.org/pack")
    monkeypatch.setenv("MEDIA_AMBIANCE_SOUND_PRESETS", "taverne=tavern.ogg")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))

    async def membership(principal, campaign):
        return principal["campaigns"].get(campaign) if campaign else "active"
    app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=path),
                     membership=membership, run_worker=False)
    with TestClient(app) as client:
        yield client, key


def gm(key):
    return headers(key, role="gm", scope="media:generate")


def scene(client, key, ident="taverne", **changes):
    body = {"name": "La taverne", "opening": "Le feu crépite.", "visuals": ["asset/a", "asset/b"],
            "sound": "taverne", **changes}
    return client.put(f"{BASE}/scenes/{ident}", json=body, headers=gm(key))


def test_gm_creates_lists_and_selects_visual(rest):
    client, key = rest
    created = scene(client, key)
    assert created.status_code == 201
    assert created.json()["sound_url"] == "https://sons.example.org/pack/tavern.ogg"
    assert created.json()["visual"] == "asset/a" and created.headers["cache-control"] == "no-store"
    chosen = client.put(f"{BASE}/scenes/taverne/visual", json={"asset_id": "asset/b"}, headers=gm(key))
    assert chosen.status_code == 200 and chosen.json()["visual"] == "asset/b"
    listing = client.get(f"{BASE}/scenes", headers=headers(key, role="player"))
    assert listing.status_code == 200 and [s["id"] for s in listing.json()["items"]] == ["taverne"]
    sounds = client.get(f"{BASE}/sounds", headers=headers(key, role="player")).json()["items"]
    assert sounds == [{"id": "taverne", "url": "https://sons.example.org/pack/tavern.ogg"}]


def test_errors_and_authorization(rest):
    client, key = rest
    assert scene(client, key).status_code == 201
    dup = scene(client, key)
    assert dup.status_code == 409 and dup.json()["error"]["details"] == [{"code": "scene_exists"}]
    assert scene(client, key, ident="cave", sound="inconnu").status_code == 422
    assert client.put(f"{BASE}/scenes/taverne/visual", json={"asset_id": "zzz"}, headers=gm(key)).status_code == 422
    assert client.put(f"{BASE}/scenes/absente/visual", json={"asset_id": "asset/a"}, headers=gm(key)).status_code == 404
    player = headers(key, role="player", scope="media:generate")
    assert client.put(f"{BASE}/scenes/x", json={"name": "n", "opening": "o"}, headers=player).status_code == 403
    assert client.post(f"{BASE}/scenes/taverne/open", json={}, headers=player).status_code == 403
    assert client.get(f"{BASE}/scenes", headers=headers(key, campaign="campaign/other")).status_code == 403
    assert client.get(f"{BASE}/scenes").status_code == 401
    assert client.put(f"{BASE}/scenes/y", json={"name": "n", "opening": "o", "extra": 1}, headers=gm(key)).status_code == 422


def test_open_scene_runs_real_voice_job_with_fake_speech(rest):
    client, key = rest
    scene(client, key)
    opened = client.post(f"{BASE}/scenes/taverne/open", json={}, headers=gm(key))
    assert opened.status_code == 202
    data = opened.json()
    assert data["narration"]["status"] == "queued" and data["sound_url"].endswith("/tavern.ogg")
    asyncio.run(client.app.state.queue.run_one())
    job = client.get("/api/v1/jobs/" + data["narration"]["job_id"].removeprefix("job/"),
                     headers=headers(key, role="gm"))
    assert job.json()["status"] == "done" and len(job.json()["segments"]) == 1


def test_open_scene_with_unknown_provider_keeps_scene(rest):
    client, key = rest
    scene(client, key)
    data = client.post(f"{BASE}/scenes/taverne/open", json={"provider": "absent"}, headers=gm(key)).json()
    assert data["narration"]["job_id"] is None and data["narration"]["error"] and data["visual"] == "asset/a"
