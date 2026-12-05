"""Page santé, lot 0 : contexte d'action dans chaque ligne, filtre de secrets, X-Request-ID propagé (SA-7)."""
import asyncio
from dataclasses import replace
import io
import json
import logging

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import httpx2
import jwt
import pytest

from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from rpg_media.core.observability import CONTEXT, NO_REQUEST_ID, JsonFormatter, begin, bind, propagate_request_id, redact
from rpg_media.mcp.server import create_mcp
from rpg_media.providers.images import OpenRouterImageProvider
from rpg_media.providers.local_gpu import LocalGpu
from rpg_media.providers.sound_banks import FreesoundBank, SoundRequest
from rpg_media.providers.speech import OpenAISpeechProvider, SpeechRequest
from .test_rest import rest  # noqa: F401
from .test_storage import headers, settings  # noqa: F401

RID = "5f0c3a52-6a43-4c4e-9a43-3c1e1f6b2d10"
SENTINELS = {
    "jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJTRU5USU5FTCJ9.c2lnbmF0dXJlU0VOVElORUw",
    "anthropic": "sk-ant-api03-SENTINELKEY0123456789",
    "openrouter": "sk-or-v1-SENTINELKEY0123456789",
    "google": "AIzaSENTINELKEY0123456789abcdef",
    "password": "SENTINEL-PASSWORD-42",
    "signature": "SENTINELSIGNATURE42",
    "pem": "MIIEvSENTINELPEMBODY",
    "prompt": "SENTINEL-PRIVATE-PROMPT",
    "hub_token": "SENTINEL-HUB-TOKEN",
}


def line(**fields):
    record = logging.LogRecord("rpg.media", logging.INFO, "x", 1, "x", (), None)
    record.__dict__.update(event="http_request", **fields)
    return JsonFormatter().format(record)


class Capture:
    def __enter__(self):
        self.stream, root = io.StringIO(), logging.getLogger()
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setFormatter(JsonFormatter())
        root.addHandler(self.handler)
        return self

    def __exit__(self, *exc):
        logging.getLogger().removeHandler(self.handler)

    def events(self):
        return [json.loads(row) for row in self.stream.getvalue().splitlines() if row.startswith("{")]

    def leaked(self):
        return [name for name, value in SENTINELS.items() if value in self.stream.getvalue()]


def test_redact_masks_known_secret_shapes_and_keeps_ordinary_fields():
    text = (f"Bearer {SENTINELS['jwt']} key={SENTINELS['anthropic']} {SENTINELS['openrouter']} {SENTINELS['google']} "
            f"password={SENTINELS['password']} https://bob:{SENTINELS['password']}@hub/x?a=1&sig={SENTINELS['signature']} "
            f"-----BEGIN PRIVATE KEY-----\n{SENTINELS['pem']}\n-----END PRIVATE KEY----- "
            f'{{"token": "{SENTINELS["password"]}"}}')
    masked = redact(text)
    assert not [name for name, value in SENTINELS.items() if value in masked], masked
    assert "password=[redacted]" in masked and "&sig=[redacted]" in masked and "://[redacted]@hub" in masked
    ordinary = '{"route": "/api/v1/assets/{ident}/file", "campaign": "campaign/alpha", "duration_ms": 1.5}'
    assert redact(ordinary) == ordinary


def test_every_line_carries_action_context_and_is_filtered():
    token = begin(RID)
    try:
        bind(user_id="user/julien", session_id="session/abc", ignored="x")
        own = json.loads(line(route="/x", status=200, campaign="campaign/alpha"))
        lib = json.loads(JsonFormatter().format(logging.LogRecord("httpx", logging.WARNING, "x", 1, "raw", (), None)))
        leaked = json.loads(line(route="Bearer " + SENTINELS["jwt"]))
    finally:
        CONTEXT.reset(token)
    assert own["request_id"] == lib["request_id"] == RID and own["campaign"] == "campaign/alpha"
    assert own["user_id"] == "user/julien" and own["session_id"] == "session/abc" and "ignored" not in own
    assert lib["event"] == "library_event" and lib["user_id"] == "user/julien" and "raw" not in json.dumps(lib)
    assert SENTINELS["jwt"] not in json.dumps(leaked)
    assert not {"request_id", "user_id", "session_id"} & set(json.loads(line(status=200)))


@pytest.mark.parametrize("httpx", [httpx, httpx2], ids=["httpx", "httpx2"])
def test_outgoing_httpx_calls_carry_the_action_request_id(httpx):
    propagate_request_id()
    propagate_request_id()  # idempotent
    seen = []
    transport = httpx.MockTransport(lambda request: seen.append(request.headers.get("x-request-id")) or httpx.Response(204))

    async def async_call():
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("http://hub.invalid/x")

    token = begin(RID)
    try:
        httpx.Client(transport=transport).get("http://hub.invalid/x")
        asyncio.run(async_call())
        httpx.Client(transport=transport).get("http://hub.invalid/x", headers={"X-Request-ID": "explicit"})
        httpx.Client(transport=transport).get("https://provider.invalid/x", extensions={NO_REQUEST_ID: True})
    finally:
        CONTEXT.reset(token)
    httpx.Client(transport=transport).get("http://hub.invalid/x")
    assert seen == [RID, RID, "explicit", None, None]


def test_third_party_providers_never_receive_our_request_id_local_gpu_does():
    propagate_request_id()
    seen = {}

    def answer(request):
        seen[request.url.host] = request.headers.get("x-request-id")
        return httpx.Response(500)

    transport = httpx.MockTransport(answer)

    async def calls():
        await LocalGpu(url="http://gpu.internal:8000", transport=transport).available()
        for call in (lambda: OpenRouterImageProvider(model="m", api_key="k", transport=transport).json_request("GET", "https://openrouter.ai/x"),
                     lambda: OpenAISpeechProvider(api_key="k", transport=transport).generate(SpeechRequest(text="Bonjour.", format="mp3")),
                     lambda: FreesoundBank(api_key="k", transport=transport).find(SoundRequest(query="rain"))):
            with pytest.raises(Exception):
                await call()

    token = begin(RID)
    try:
        asyncio.run(calls())
    finally:
        CONTEXT.reset(token)
    assert seen == {"gpu.internal": RID, "openrouter.ai": None, "api.openai.com": None, "freesound.org": None}


@pytest.fixture
def hub_env(settings, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    jwks = tmp_path / "public.json"
    jwks.write_text(json.dumps({"keys": [jwk]}))
    token = tmp_path / "hub.token"
    token.write_text(SENTINELS["hub_token"])
    token.chmod(0o600)
    seen = []

    def hub(request):
        seen.append(request.headers.get("x-request-id"))
        return httpx.Response(200, json={"subject": request.url.params["subject"], "active": True, "role": "gm",
                                         "campaign_ref": request.url.params.get("campaign_ref", "")})

    app = create_app(replace(settings, development=True, issuer="urn:rpg:dev:local", jwks_file=jwks),
                     membership=HubMembership(token_file=token, transport=httpx.MockTransport(hub)), run_worker=False)
    with TestClient(app) as client:
        yield client, key, seen


def test_generation_request_logs_user_no_sentinel_and_propagates_to_hub_and_job(hub_env):
    client, key, seen = hub_env
    auth = headers(key, sub="user/alice", role="gm", scope="media:generate")
    prompt = f"{SENTINELS['prompt']} password={SENTINELS['password']} {SENTINELS['anthropic']} {SENTINELS['openrouter']}"
    with Capture() as logs:
        response = client.post(f"/api/v1/images?token={SENTINELS['password']}&sig={SENTINELS['signature']}",
            headers={**auth, "X-Request-ID": RID},
            json={"image": {"type": "portrait", "prompt": prompt, "width": 64, "height": 64},
                  "campaign_ref": "campaign/alpha", "provider": "fake-image"})
        assert response.status_code == 202, response.text
        assert seen and set(seen) == {RID}
        seen.clear()
        assert asyncio.run(client.app.state.queue.run_one())  # worker pass, outside the request
    assert seen and set(seen) == {RID}
    assert not logs.leaked(), logs.leaked()
    events = logs.events()
    request = next(e for e in events if e["event"] == "http_request" and e["request_id"] == RID)
    assert request["user_id"] == "user/alice" and request["route"] == "/api/v1/images"
    worker = [e for e in events if e["event"] == "library_event" and e.get("request_id") == RID]
    assert worker and all(e["user_id"] == "user/alice" for e in worker)


def test_stdio_tool_opens_its_own_context_with_user(rest, tmp_path, monkeypatch):
    client, key, _ = rest
    path = tmp_path / "access.token"
    path.write_text(headers(key, sub="user/bob")["Authorization"].removeprefix("Bearer "))
    path.chmod(0o600)
    monkeypatch.setenv("RPG_TOKEN_FILE", str(path))
    server = create_mcp(client.app.state.queue, client.app.state.store, client.app.state.identity, transport="stdio")
    with Capture() as logs:
        assert not asyncio.run(server.call_tool("list_styles", {})).is_error
        assert not asyncio.run(server.call_tool("list_styles", {})).is_error
    tools = [e for e in logs.events() if e["event"] == "mcp_tool"]
    assert len(tools) == 2 and tools[0]["request_id"] != tools[1]["request_id"]
    assert all(e["user_id"] == "user/bob" for e in tools)
    assert CONTEXT.get() is None
