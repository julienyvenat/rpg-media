from dataclasses import replace
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import time
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from PIL import Image
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from rpg_media.api.app import create_app
from rpg_media.config import Settings
from rpg_media.core.storage import AssetStore


@pytest.fixture
def png():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def settings(tmp_path):
    data = tmp_path/"data"
    return Settings(data, "sqlite:///"+str(data/"media.sqlite"))


def metadata(**changes):
    return {"type":"portrait", "mime":"image/png", "owner_sub":"user/alice", "campaign_ref":"campaign/alpha",
            "provider":"fake", "request_fingerprint":"a"*64, "prompt":"private secret prompt",
            "cost_amount":Decimal("0.125"), "provenance":{"source_ref":"rules:spell/fireball",
                "edition_id":"dnd5e-srd-5.2.1", "license":"CC-BY-4.0", "attribution":{"en":"Test", "fr":"Test"}}, **changes}


def principal(sub="user/alice", campaign="campaign/alpha", role="player", use="user"):
    return {"sub":sub, "campaigns":{campaign:role}, "token_use":use}


def test_atomic_storage_deduplication_metadata_and_reopen(settings, png):
    store = AssetStore(settings)
    first = store.create(png, **metadata())
    second = store.create(png, **metadata(provenance={"source_ref":"codex:npc/bob", "license":None}))
    assert first.id != second.id and first.content_sha256 == second.content_sha256
    assert store.blob_path(first).read_bytes() == png
    assert len(list(store.blobs.rglob("*.png"))) == 1
    assert not list(store.blobs.rglob(".asset-*"))
    store.close()
    reopened = AssetStore(settings)
    loaded = reopened.get(first.id.split("/")[1], principal(role='gm'))
    assert loaded.size_bytes == len(png) and loaded.cost_amount == Decimal("0.125")
    assert loaded.provenance["attribution"] == {"en":"Test", "fr":"Test"}
    assert loaded.created_at is not None
    assert reopened.get(second.id.split("/")[1], principal(role="gm")).provenance != loaded.provenance
    reopened.close()


def test_scope_and_campaign_isolation(settings, png):
    store = AssetStore(settings)
    asset = store.create(png, **metadata())
    ident = asset.id.split("/")[1]
    assert store.get(ident, principal("user/gm",role="gm"))
    assert store.get(ident, principal("user/bob")) is None
    assert store.get(ident, principal("user/gm",campaign="campaign/other",role="gm")) is None
    assert store.get(ident, principal("user/alice",campaign="campaign/other")) is None
    assert store.get(ident, principal("service/gm-agents",role="gm",use="service"))
    assert store.get(ident, principal("service/gm-agents",role="player",use="service")) is None
    with Session(store.engine) as session:
        asset.revealed = True
        session.add(asset)
        session.commit()
    assert store.get(ident, principal("user/bob"))
    assert store.get("../../etc/passwd", principal()) is None
    store.close()


@pytest.mark.parametrize("content,changes", [(b"", {}), (b"not a png", {}),
    (b"<script>alert(1)</script>", {"mime":"text/html"}), (b"ID3test", {"mime":"audio/mpeg"})])
def test_reject_invalid_media(settings, content, changes):
    store = AssetStore(settings)
    with pytest.raises(ValueError):
        store.create(content, **metadata(**changes))
    assert not list(store.blobs.rglob(".asset-*"))
    store.close()


def test_size_and_cost_limits(settings, png):
    store = AssetStore(replace(settings,max_asset_bytes=1))
    with pytest.raises(ValueError):
        store.create(png, **metadata())
    store.close()
    store = AssetStore(settings)
    for amount in ("-1", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            store.create(png, **metadata(cost_amount=amount))
    store.close()


def test_write_failure_has_no_metadata_or_partial_blob(settings, png, monkeypatch):
    store = AssetStore(settings)
    import rpg_media.core.storage as storage
    def fail(*args):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError):
        store.create(png, **metadata())
    assert not list(store.blobs.rglob(".asset-*")) and not list(store.blobs.rglob("*.png"))
    store.close()


def test_symlink_storage_refused(settings, tmp_path):
    settings.data_dir.mkdir()
    (settings.data_dir/"blobs").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        AssetStore(settings)


@pytest.fixture
def secured_client(settings, tmp_path, png):
    private = rsa.generate_private_key(public_exponent=65537,key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update(kid="test-key",use="sig",alg="RS256")
    path=tmp_path/"jwks.json"
    path.write_text(json.dumps({"keys":[jwk]}))
    configured=replace(settings,development=True,issuer="urn:rpg:dev:local",jwks_file=path)
    async def membership(actor,campaign):
        return actor['campaigns'].get(campaign)
    with TestClient(create_app(configured,membership=membership)) as client:
        asset=client.app.state.store.create(png,**metadata())
        yield client, private, asset


def headers(private, *, sub="user/alice", campaign="campaign/alpha", role="player", scope="media:read", **changes):
    now=int(time.time())
    claims={"iss":"urn:rpg:dev:local", "aud":"rpg-media", "sub":sub, "roles":["user"],
            "token_use":"user", "campaigns":{campaign:role}, "scope":[scope], "jti":str(uuid4()),
            "iat":now,"nbf":now,"exp":now+300,**changes}
    token=jwt.encode(claims,private,algorithm="RS256",headers={"kid":"test-key","typ":"at+jwt"})
    return {"Authorization":"Bearer "+token}


def test_private_file_etag_and_authorization_before_304(secured_client, png):
    client,key,asset=secured_client
    ident=asset.id.split("/")[1]
    path=f"/api/v1/assets/{ident}/file"
    authorized=headers(key,role="gm")
    response=client.get(path,headers=authorized)
    assert response.status_code==200 and response.content==png
    assert response.headers["content-type"]=="image/png"
    assert response.headers["etag"]=='"'+hashlib.sha256(png).hexdigest()+'"'
    assert response.headers["cache-control"]=="no-store"
    assert response.headers["x-content-type-options"]=="nosniff"
    etag={"If-None-Match":response.headers["etag"]}
    assert client.get(path,headers={**authorized,**etag}).status_code==304
    assert client.get(path,headers=etag).status_code==401
    assert client.get(path,headers={**headers(key,sub="user/bob"),**etag}).status_code==404
    assert client.get(path,headers=headers(key,scope="media:generate")).status_code==403
    assert client.get(path,headers=headers(key,campaign="campaign/other",sub="user/gm",role="gm")).status_code==404
    body=client.get(f"/api/v1/assets/{ident}",headers=authorized).json()
    assert body["provenance"]["license"]=="CC-BY-4.0" and body["created_at"].endswith("Z")
    assert body["cost_amount"]=="0.125000"
    assert "prompt" not in body and "owner_sub" not in body
    assert str(client.app.state.store.settings.data_dir) not in json.dumps(body)


def test_invalid_or_missing_jwt_is_safe(secured_client):
    client,key,asset=secured_client
    url=f"/api/v1/assets/{asset.id.split('/')[1]}/file"
    for auth in ({}, {"Authorization":"Bearer SUPER_SECRET"}, headers(key,aud="rpg-characters")):
        result=client.get(url,headers=auth)
        assert result.status_code==401
        assert result.json()["error"]["code"]=="unauthorized"
        assert result.headers["www-authenticate"]=="Bearer"
        assert "SUPER_SECRET" not in result.text


def test_environment_config(monkeypatch,tmp_path):
    monkeypatch.setenv("MEDIA_DATA_DIR",str(tmp_path))
    monkeypatch.setenv("MEDIA_DEVELOPMENT","false")
    monkeypatch.setenv("MEDIA_JWKS_FILE","/tmp/public.json")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.delenv("MEDIA_JWKS_FILE")
    assert Settings.from_env().data_dir==tmp_path
