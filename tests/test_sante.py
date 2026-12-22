"""Page santé, lot 1 : /healthz enrichi, `metrics` sous jeton, journaux relevables (SA-5, SA-8 à SA-11, SA-16)."""
import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest
from sqlmodel import Session

from rpg_media.api.app import create_app
from rpg_media.core.jobs import Generation, JobError
from rpg_media.core.models import Job
from rpg_media.core.observability import Journal
from rpg_media.core.sante import AI_PROVIDERS, ProviderStats
from rpg_media.providers.images import ProviderError
from rpg_media.providers.local_gpu import LocalImageProvider, LocalSpeechProvider
from rpg_media.providers.piper_speech import PiperSpeechProvider
from rpg_media.providers.registry import ProviderRegistry
from rpg_media.providers.speech import SpeechRequest
from .test_storage import headers, settings  # noqa: F401

TOKEN = "jeton-sante-de-test"
SANTE = {"X-Sante-Token": TOKEN}
SENTINEL = "SENTINEL-" + "7f3a9c"


async def allowed(principal, campaign):
    return principal["campaigns"].get(campaign) if campaign else "active"


@pytest.fixture
def make(settings, tmp_path, monkeypatch):  # noqa: F811
    """Fabrique d'applications : l'environnement est lu à la création, comme en production."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path / "public.json"
    path.write_text(json.dumps({"keys": [jwk]}))
    monkeypatch.setenv("RPG_SANTE_TOKEN", TOKEN)
    monkeypatch.delenv("RPG_VERSION", raising=False)
    AI_PROVIDERS.rows.clear()

    def build(**kwargs):
        app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=path),
                         membership=allowed, run_worker=False, **kwargs)
        app.state.key = key
        return app
    return build


def gpu_transport(answer):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return answer(request)
    return httpx.MockTransport(handler), calls


def test_healthz_body_follows_the_contract(make):
    with TestClient(make()) as client:
        response = client.get("/healthz")
    body = response.json()
    assert response.status_code == 200 and list(body) == ["status", "service", "version", "started_at", "dependencies"]
    assert (body["status"], body["service"], body["version"]) == ("ok", "rpg-media", None)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", body["started_at"])
    assert set(body["dependencies"]) == {"database", "storage"}  # pas de serveur GPU configuré
    for dependency in body["dependencies"].values():
        assert dependency["status"] == "ok" and type(dependency["latency_ms"]) is int
    assert "/healthz" not in client.get("/api/openapi.json").text


def test_version_comes_from_the_image(make, monkeypatch):
    monkeypatch.setenv("RPG_VERSION", "3f2c9ab")
    with TestClient(make()) as client:
        assert client.get("/healthz").json()["version"] == "3f2c9ab"
    monkeypatch.setenv("RPG_VERSION", "")
    with TestClient(make()) as client:
        assert client.get("/healthz").json()["version"] is None


def test_database_down_degrades_without_error_text_and_checks_are_cached(make, monkeypatch):
    app = make()
    engine = app.state.store.engine
    calls = []
    connect = engine.connect

    def counted():
        calls.append(1)
        return connect()
    monkeypatch.setattr(engine, "connect", counted)
    with TestClient(app) as client:
        client.get("/healthz")
        client.get("/healthz")
        assert len(calls) == 1  # gardé 10 s : un seul SELECT 1

        def broken():
            raise RuntimeError(SENTINEL + " connexion refusée")
        monkeypatch.setattr(engine, "connect", broken)
        health = app.state.health
        health.cached = (health.cached[0] - 11, health.cached[1])  # dix secondes plus tard
        response = client.get("/healthz")
    assert response.status_code == 200 and response.json()["status"] == "degraded"
    assert response.json()["dependencies"]["database"]["status"] == "down"
    assert type(response.json()["dependencies"]["database"]["latency_ms"]) is int
    assert SENTINEL not in response.text and "RuntimeError" not in response.text


def test_storage_not_writable_is_down(make):
    app = make()
    with TestClient(app) as client:
        app.state.health.store = type("Store", (), {"engine": app.state.store.engine,
                                                    "settings": replace(app.state.store.settings, data_dir=app.state.store.settings.data_dir / "absent")})()
        body = client.get("/healthz").json()
    assert body["dependencies"]["storage"]["status"] == "down" and body["status"] == "degraded"


def test_metrics_only_with_the_right_token(make, monkeypatch):
    with TestClient(make()) as client:
        assert "metrics" not in client.get("/healthz").json()
        assert "metrics" not in client.get("/healthz", headers={"X-Sante-Token": "mauvais"}).json()
        assert "metrics" not in client.get("/healthz", headers={"X-Sante-Token": "é".encode("latin-1")}).json()
        assert set(client.get("/healthz", headers=SANTE).json()["metrics"]) == {"storage", "jobs", "gpu", "ai_providers"}
    for empty in ("", None):
        if empty is None:
            monkeypatch.delenv("RPG_SANTE_TOKEN")
        else:
            monkeypatch.setenv("RPG_SANTE_TOKEN", empty)
        with TestClient(make()) as client:
            assert "metrics" not in client.get("/healthz", headers={"X-Sante-Token": ""}).json()
            assert client.get("/healthz/journaux", headers={"X-Sante-Token": ""}).status_code == 404


def test_media_metrics_storage_and_providers_without_private_values(make):
    app = make()
    with TestClient(app) as client:
        key = app.state.key
        auth = headers(key, scope="media:generate")
        submitted = client.post("/api/v1/images", headers=auth, json={
            "image": {"type": "portrait", "prompt": SENTINEL, "width": 64, "height": 64},
            "campaign_ref": "campaign/alpha", "provider": "fake-image"})
        assert submitted.status_code == 202
        asyncio.run(app.state.queue.run_one())
        metrics = client.get("/healthz", headers=SANTE).json()["metrics"]
    assert set(metrics["storage"]) == {"free_bytes", "total_bytes"} and 0 < metrics["storage"]["free_bytes"] <= metrics["storage"]["total_bytes"]
    assert metrics["jobs"]["queued"] == {"image": 0, "speech": 0, "sound": 0, "music": 0}  # la demande a été traitée
    assert metrics["gpu"] == {"configured": False, "reachable": None, "busy": None, "memory_used_bytes": None,
                              "memory_total_bytes": None}
    assert metrics["ai_providers"] and set(metrics["ai_providers"][0]) == {
        "provider", "kind", "session_id", "calls", "errors", "slow", "relays", "last_error_at"}
    encoded = json.dumps(metrics)
    assert SENTINEL not in encoded and "user/alice" not in encoded
    assert not re.search(r"cost|eur|price|key|prompt|token|secret", encoded, re.I)


def test_jobs_are_counted_by_kind_from_active_and_recent_failed_rows(make):
    app = make()
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    with Session(app.state.store.engine) as session:
        for status, kind, updated in (("queued", "image", None), ("queued", "speech", None), ("running", "sound", None),
                                      ("failed", "speech", None), ("failed", "image", old), ("done", "image", None)):
            job = Job(status=status, request_fingerprint=uuid4().hex * 2, owner_sub="user/alice", request={"kind": kind})
            if updated:
                job.updated_at = updated
            session.add(job)
        session.commit()
    with TestClient(app) as client:
        jobs = client.get("/healthz", headers=SANTE).json()["metrics"]["jobs"]
    assert jobs == {"queued": {"image": 1, "speech": 1, "sound": 0, "music": 0},
                    "running": {"image": 0, "speech": 0, "sound": 1, "music": 0},
                    "failed_last_hour": {"image": 0, "speech": 1, "sound": 0, "music": 0}}


def test_ai_providers_count_calls_by_registry_key_kind_and_session(make):
    app = make()
    with TestClient(app) as client:
        auth = headers(app.state.key, scope="media:generate")
        assert client.post("/api/v1/images", headers=auth, json={
            "image": {"type": "portrait", "prompt": SENTINEL, "width": 64, "height": 64},
            "campaign_ref": "campaign/alpha", "provider": "fake-image"}).status_code == 202
        asyncio.run(app.state.queue.run_one())
        lines = client.get("/healthz", headers=SANTE).json()["metrics"]["ai_providers"]
    assert lines == [{"provider": "fake-image", "kind": "image", "session_id": "campaign/alpha", "calls": 1, "errors": 0,
                      "slow": 0, "relays": 0, "last_error_at": None}]


def test_provider_stats_errors_slow_and_bounded_lines():
    stats = ProviderStats(limit=3)
    stats.call("openrouter-image", "image", "campaign/a", seconds=21.0, error=True)
    stats.call("openrouter-image", "image", "campaign/a", seconds=1.0)
    row = stats.snapshot()[0]
    assert (row["calls"], row["errors"], row["slow"]) == (2, 1, 1)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", row["last_error_at"])
    for session in ("campaign/b", "campaign/c"):
        stats.call("local-image", "image", session, seconds=0.1)
    stats.relay("openrouter-image", "image", "campaign/a")  # mise à jour : la ligne devient la plus récente
    stats.call("piper-speech", "speech", None, seconds=0.1)
    assert [(r["provider"], r["session_id"]) for r in stats.snapshot()] == [
        ("local-image", "campaign/c"), ("openrouter-image", "campaign/a"), ("piper-speech", None)]


def test_relays_count_on_the_local_server_that_did_not_answer(make):
    transport, _ = gpu_transport(lambda request: httpx.Response(503))
    providers = ProviderRegistry({"local-speech": LocalSpeechProvider(url="http://gpu.internal:8000", transport=transport),
                                  "local-image": LocalImageProvider(url="http://gpu.internal:8000", transport=transport),
                                  "piper-speech": PiperSpeechProvider(url="http://piper.internal:5000")})
    app = make(providers=providers)
    queue = app.state.queue
    speech = Generation(provider="default", campaign_ref="campaign/alpha", speech=SpeechRequest(
        text="Bonjour.", format="wav", reference_asset_id="asset/" + str(uuid4()), reference_text="Bonjour."))
    image = Generation(provider="default", campaign_ref="campaign/alpha",
                       image={"type": "portrait", "prompt": "x", "width": 64, "height": 64})

    async def resolve():
        with suppress(JobError, ProviderError):
            await queue.resolve_identity_voice(speech)
        with suppress(JobError, ProviderError):
            await queue.resolve_generation(image)
    with TestClient(app):
        asyncio.run(resolve())
    relays = {(r["provider"], r["kind"], r["session_id"]): r["relays"] for r in AI_PROVIDERS.snapshot()}
    assert relays == {("local-speech", "speech", "campaign/alpha"): 1, ("local-image", "image", "campaign/alpha"): 1}


def test_gpu_dependency_and_metrics_from_the_cached_health(make):
    state = {"up": True}

    def answer(request):
        if not state["up"]:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"status": "ok", "busy": True, "models": {"loaded": "x"},
                                         "memory_used_bytes": 6, "memory_total_bytes": 8})
    transport, calls = gpu_transport(answer)
    app = make(providers=ProviderRegistry({"local-speech": LocalSpeechProvider(url="http://gpu.internal:8000",
                                                                               transport=transport)}))
    with TestClient(app) as client:
        body = client.get("/healthz", headers=SANTE).json()
        assert body["status"] == "ok" and body["dependencies"]["gpu"]["status"] == "ok"
        assert type(body["dependencies"]["gpu"]["latency_ms"]) is int
        assert body["metrics"]["gpu"] == {"configured": True, "reachable": True, "busy": True,
                                          "memory_used_bytes": 6, "memory_total_bytes": 8}
        health = app.state.health
        health.cached = (health.cached[0] - 11, health.cached[1])
        client.get("/healthz")
        assert calls == ["/health"]  # l'état du serveur GPU est gardé 30 s
        state["up"] = False
        health.cached, health.gpu_cached = None, (health.gpu_cached[0] - 31, health.gpu_cached[1])
        body = client.get("/healthz", headers=SANTE).json()
    assert body["status"] == "degraded" and body["dependencies"]["gpu"]["status"] == "degraded"
    assert body["dependencies"]["database"]["status"] == "ok"
    assert body["metrics"]["gpu"] == {"configured": True, "reachable": False, "busy": None,
                                      "memory_used_bytes": None, "memory_total_bytes": None}


def test_journaux_hidden_without_token(make):
    with TestClient(make()) as client:
        for query in ("", "?after=abc", "?limit=0"):
            response = client.get("/healthz/journaux" + query, headers={"X-Sante-Token": "mauvais"})
            assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
            assert "journaux" not in response.text
        assert client.get("/healthz/journaux?limit=abc", headers=SANTE).status_code == 422
        assert client.get("/healthz/journaux?limit=5001", headers=SANTE).json()["error"]["code"] == "validation_error"


def test_journaux_return_filtered_request_lines_after_a_seq(make):
    with TestClient(make()) as client:
        start = client.get("/healthz/journaux?limit=5000", headers=SANTE).json()
        after = start["next"]
        request_id = str(uuid4())
        response = client.get("/api/v1/assets/" + str(uuid4()),
                              headers={"X-Request-ID": request_id, "Authorization": "Bearer " + SENTINEL + "-jeton"})
        assert response.status_code == 401
        client.get("/healthz", headers=SANTE)
        raw = client.get(f"/healthz/journaux?after={after}", headers=SANTE)
        page = json.loads(raw.text)  # corps assemblé par concaténation : du JSON valide, `seq` dans chaque ligne
        assert raw.headers["content-type"] == "application/json" and all(type(line["seq"]) is int for line in page["lines"])
        again = client.get(f"/healthz/journaux?after={page['next']}", headers=SANTE).json()
        limited = client.get(f"/healthz/journaux?after={after}&limit=1", headers=SANTE).json()
    assert page["instance"] == start["instance"] and page["lost"] == 0
    lines = page["lines"]
    http = [line for line in lines if line["event"] == "http_request" and line.get("request_id") == request_id]
    assert len(http) == 1 and http[0]["route"] == "/api/v1/assets/{ident}" and http[0]["status"] == 401
    assert [line["seq"] for line in lines] == sorted(line["seq"] for line in lines) and lines[0]["seq"] > after
    assert page["next"] == lines[-1]["seq"]
    assert not any(str(line.get("route", "")).startswith("/healthz") for line in lines)
    assert SENTINEL not in json.dumps(page)
    # Le client de test journalise ses propres appels (httpx, hors requête) : aucune ligne de requête du service.
    assert not [line for line in again["lines"] if line["event"] == "http_request"]
    assert len(limited["lines"]) == 1 and limited["next"] == limited["lines"][0]["seq"]


def test_journal_ring_counts_lost_lines_and_keeps_strings():
    journal = Journal(size=3)
    for index in range(5):
        journal.add(json.dumps({"event": "x", "n": index}))
    page = json.loads(journal.read(0, 10))
    assert [line["seq"] for line in page["lines"]] == [3, 4, 5] and page["lost"] == 2 and page["next"] == 5
    assert all(line["event"] == "x" and line["n"] == line["seq"] - 1 for line in page["lines"])
    assert json.loads(journal.read(1, 10))["lost"] == 1 and json.loads(journal.read(2, 10))["lost"] == 0
    assert json.loads(journal.read(5, 10)) == {"instance": page["instance"], "next": 5, "lost": 0, "lines": []}
    assert isinstance(journal.lines[0][1], str)
