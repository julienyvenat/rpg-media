import asyncio
import json
import logging
import os
import threading
import traceback

import httpx
import pytest
from rpg_kit.secrets import PrivateFileError

from rpg_media.core.jobs import JobError
from rpg_media.core.membership import HubMembership
from rpg_media.core.service_token import ServiceTokenError, ServiceTokenProvider

SECRET = "S3CRET-" + "x" * 40


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class Hub:
    """Simulated hub: service-token + identity/check, with the real request contract."""

    def __init__(self, *, expires_in=300, status=200, headers=None, body=None):
        self.expires_in, self.status, self.headers, self.body = expires_in, status, headers or {}, body
        self.tokens, self.checks = [], []

    def __call__(self, request):
        if request.url.path == "/api/v1/auth/service-token":
            self.tokens.append(request)
            if self.status != 200:
                return httpx.Response(self.status, headers=self.headers, json={"detail": "refused " + SECRET})
            if self.body is not None:
                return httpx.Response(200, content=self.body)
            return httpx.Response(200, json={"access_token": "JWT%d" % len(self.tokens), "token_type": "Bearer",
                                             "expires_in": self.expires_in})
        self.checks.append(request)
        return httpx.Response(200, json={"subject": "user/alice", "campaign_ref": "campaign/a", "active": True, "role": "gm"})


def secret_file(tmp_path, content=SECRET + "\n", mode=0o600):
    path = tmp_path / "hub.secret"
    path.write_text(content)
    path.chmod(mode)
    return path


def provider(tmp_path, hub, clock=None, **kw):
    return ServiceTokenProvider("https://hub.test", secret_file(tmp_path, **kw), transport=httpx.MockTransport(hub),
                                clock=clock or Clock())


def test_request_contract_and_cache_then_renewal(tmp_path):
    hub, clock = Hub(expires_in=300), Clock()
    get = provider(tmp_path, hub, clock)
    assert asyncio.run(get()) == "JWT1"
    request = hub.tokens[0]
    assert request.method == "POST" and str(request.url) == "https://hub.test/api/v1/auth/service-token"
    assert json.loads(request.content) == {"service": "media", "secret": SECRET, "audience": "rpg-hub",
                                           "scopes": ["hub:membership"]}
    assert "origin" not in request.headers and "authorization" not in request.headers
    clock.now += 269
    assert asyncio.run(get()) == "JWT1" and len(hub.tokens) == 1   # still cached (30 s margin)
    clock.now += 2
    assert asyncio.run(get()) == "JWT2" and len(hub.tokens) == 2   # inside the margin: renewed


def test_short_ttl_still_cached_half_life(tmp_path):
    hub, clock = Hub(expires_in=20), Clock()
    get = provider(tmp_path, hub, clock)
    assert asyncio.run(get()) == "JWT1"
    clock.now += 9
    assert asyncio.run(get()) == "JWT1"
    clock.now += 2
    assert asyncio.run(get()) == "JWT2"


def test_concurrent_callers_share_one_issuance(tmp_path):
    hub = Hub()
    get = provider(tmp_path, hub)

    async def run():
        return await asyncio.gather(*(get() for _ in range(8)))
    assert set(asyncio.run(run())) == {"JWT1"} and len(hub.tokens) == 1


@pytest.mark.parametrize("status,reason", [(500, "hub_unavailable")])
def test_failure_is_clear_secret_free_and_not_retried_in_a_tight_loop(tmp_path, status, reason, caplog):
    hub, clock = Hub(status=status), Clock()
    get = provider(tmp_path, hub, clock)
    caplog.set_level(logging.DEBUG)
    for _ in range(5):
        with pytest.raises(ServiceTokenError) as info:
            asyncio.run(get())
        assert info.value.reason == reason
        assert SECRET not in str(info.value) and SECRET not in repr(info.value) and info.value.__cause__ is None
        assert not info.value.__suppress_context__ or info.value.__context__ is None or SECRET not in repr(info.value.__context__)
    assert len(hub.tokens) == 1                      # back-off: 4 calls answered without contacting the hub
    clock.now += 6
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    assert len(hub.tokens) == 2
    assert SECRET not in caplog.text


@pytest.mark.parametrize("status,reason", [(401, "hub_unauthorized"), (403, "hub_forbidden")])
def test_auth_refusal_one_request_per_300s_and_secret_free(tmp_path, status, reason, caplog):
    hub, clock = Hub(status=status), Clock()
    get = provider(tmp_path, hub, clock)
    caplog.set_level(logging.DEBUG)
    for _ in range(60):
        with pytest.raises(ServiceTokenError) as info:
            asyncio.run(get())
        assert info.value.reason == reason and SECRET not in repr(info.value) and info.value.__cause__ is None
        clock.now += 5
    assert len(hub.tokens) == 1                      # 300 s of traffic, a single request
    clock.now += 1
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    assert len(hub.tokens) == 2                      # fallback delay elapsed
    assert SECRET not in caplog.text
    assert SECRET not in repr(vars(get))             # only the file signature is kept


@pytest.mark.parametrize("status", [401, 403])
def test_auth_refusal_ends_when_secret_file_changes(tmp_path, status):
    hub, clock = Hub(status=status), Clock()
    get = provider(tmp_path, hub, clock)
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    assert len(hub.tokens) == 1
    path = tmp_path / "hub.secret"
    new = "N3W-" + "y" * 40 + "\n"
    path.write_text(new)                             # same mtime tick possible, but size/inode differ
    hub.status = 200
    assert asyncio.run(get()) == "JWT2" and len(hub.tokens) == 2   # immediate, no waiting
    assert json.loads(hub.tokens[1].content)["secret"] == new.strip()


def test_auth_refusal_detects_same_size_rewrite_via_mtime(tmp_path):
    hub, clock = Hub(status=401), Clock()
    get = provider(tmp_path, hub, clock)
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    path = tmp_path / "hub.secret"
    st = path.stat()
    path.write_text("Z" * 40 + "\n")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    assert len(hub.tokens) == 2


def test_blocked_calls_raise_fresh_exceptions(tmp_path):
    for status in (401, 500, 429):
        hub, clock = Hub(status=status), Clock()
        get = provider(tmp_path, hub, clock)
        errors = []
        for _ in range(4):
            with pytest.raises(ServiceTokenError) as info:
                asyncio.run(get())
            errors.append(info.value)
        assert len({id(e) for e in errors[1:]}) == 3 and errors[1] is not errors[0]
        assert len(hub.tokens) == 1
        depths = {len(traceback.extract_tb(e.__traceback__)) for e in errors[1:]}
        assert len(depths) == 1                      # traceback does not grow call after call
        for e in errors[1:]:
            assert e.reason == errors[0].reason and e.__cause__ is None and e.__suppress_context__


def test_rate_limit_honours_retry_after_then_recovers(tmp_path):
    hub, clock = Hub(status=429, headers={"Retry-After": "120"}), Clock()
    get = provider(tmp_path, hub, clock)
    with pytest.raises(ServiceTokenError) as info:
        asyncio.run(get())
    assert info.value.reason == "hub_rate_limited"
    clock.now += 119
    with pytest.raises(ServiceTokenError):
        asyncio.run(get())
    assert len(hub.tokens) == 1
    hub.status = 200
    clock.now += 2
    assert asyncio.run(get()) == "JWT2"


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"access_token":"a b","expires_in":300}',
                                  b'{"access_token":"x","expires_in":301}', b'{"access_token":"x","expires_in":true}',
                                  b'{"access_token":"x"}', b"x" * 20000])
def test_malformed_hub_answer_is_refused(tmp_path, body):
    with pytest.raises(ServiceTokenError) as info:
        asyncio.run(provider(tmp_path, Hub(body=body))())
    assert info.value.reason == "invalid_response"


def test_network_error_is_generic(tmp_path):
    def boom(request):
        raise httpx.ConnectError("connect to " + SECRET)
    get = ServiceTokenProvider("https://hub.test", secret_file(tmp_path), transport=httpx.MockTransport(boom))
    with pytest.raises(ServiceTokenError) as info:
        asyncio.run(get())
    assert info.value.reason == "hub_unavailable" and SECRET not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("content,mode,reason", [
    (None, None, "missing"), ("", 0o600, "invalid"), ("\n", 0o600, "invalid"), ("short", 0o600, "invalid"),
    ("x" * 129, 0o600, "invalid"), ("x" * 40 + " " + "y" * 10, 0o600, "invalid"), (SECRET, 0o644, "insecure"),
    (SECRET, 0o640, "insecure"), ("x" * 300, 0o600, "too_large")])
def test_bad_secret_file_means_no_http_and_no_leak(tmp_path, content, mode, reason):
    def forbidden(request):
        pytest.fail("No HTTP request without a valid secret")
    path = tmp_path / "hub.secret"
    if content is not None:
        path.write_text(content)
        path.chmod(mode)
    get = ServiceTokenProvider("https://hub.test", path, transport=httpx.MockTransport(forbidden))
    with pytest.raises(PrivateFileError) as info:
        asyncio.run(get())
    assert info.value.reason == reason and SECRET not in str(info.value)


def test_secret_file_must_be_configured(tmp_path):
    with pytest.raises(PrivateFileError):
        asyncio.run(ServiceTokenProvider("https://hub.test", None, transport=httpx.MockTransport(Hub()))())


def test_membership_uses_service_token_and_hides_failures(tmp_path, caplog):
    hub = Hub()
    check = HubMembership("https://hub.test", secret_file=secret_file(tmp_path), transport=httpx.MockTransport(hub))
    assert asyncio.run(check({"sub": "user/alice"}, "campaign/a")) == "gm"
    assert asyncio.run(check({"sub": "user/alice"}, "campaign/a")) == "gm"
    assert len(hub.tokens) == 1 and len(hub.checks) == 2
    assert hub.checks[0].headers["authorization"] == "Bearer JWT1"
    assert SECRET not in str(hub.checks[0].url)
    bad = HubMembership("https://hub.test", secret_file=tmp_path / "missing", transport=httpx.MockTransport(Hub()))
    with pytest.raises(JobError, match="hub_unavailable"):
        asyncio.run(bad({"sub": "user/alice"}, "campaign/a"))
    refused = HubMembership("https://hub.test", secret_file=secret_file(tmp_path), transport=httpx.MockTransport(Hub(status=401)))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(JobError, match="hub_unavailable") as info:
        asyncio.run(refused({"sub": "user/alice"}, "campaign/a"))
    assert SECRET not in caplog.text and SECRET not in repr(info.value)


def test_secret_wins_over_token_file_and_fallback_without_secret(tmp_path):
    token = tmp_path / "hub.token"
    token.write_text("FILE_TOKEN\n")
    token.chmod(0o600)
    hub = Hub()
    both = HubMembership("https://hub.test", token, secret_file=secret_file(tmp_path), transport=httpx.MockTransport(hub))
    asyncio.run(both({"sub": "user/alice"}, "campaign/a"))
    assert hub.checks[0].headers["authorization"] == "Bearer JWT1" and len(hub.tokens) == 1
    hub = Hub()
    legacy = HubMembership("https://hub.test", token, transport=httpx.MockTransport(hub))
    asyncio.run(legacy({"sub": "user/alice"}, "campaign/a"))
    assert hub.tokens == [] and hub.checks[0].headers["authorization"] == "Bearer FILE_TOKEN"


def test_create_app_reads_media_hub_secret_file(tmp_path, monkeypatch):
    from rpg_media.api.app import create_app
    from rpg_media.config import Settings
    monkeypatch.setenv("MEDIA_HUB_SECRET_FILE", str(secret_file(tmp_path)))
    monkeypatch.delenv("MEDIA_HUB_TOKEN_FILE", raising=False)
    app = create_app(Settings(tmp_path / "data", "sqlite:///" + str(tmp_path / "m.sqlite")), run_worker=False)
    assert app.state.queue.membership.provider is not None


def _capture_server(handler_body):
    """Tiny real HTTP server on 127.0.0.1 recording every request (method, path, body)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.command, self.path, self.rfile.read(int(self.headers.get("content-length", 0)))))
            status, payload = handler_body()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, seen


def test_environment_proxies_are_never_used_for_the_secret(tmp_path, monkeypatch):
    """trust_env=False: HTTP(S)_PROXY / ALL_PROXY must not capture the secret-bearing token request."""
    hub, hub_seen = _capture_server(lambda: (200, json.dumps(
        {"access_token": "JWTREAL", "token_type": "Bearer", "expires_in": 300}).encode()))
    proxy, proxy_seen = _capture_server(lambda: (502, b"{}"))
    try:
        proxy_url = "http://127.0.0.1:%d" % proxy.server_address[1]
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, proxy_url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "does-not-exist.pem"))
        get = ServiceTokenProvider("http://127.0.0.1:%d" % hub.server_address[1], secret_file(tmp_path))
        assert asyncio.run(get()) == "JWTREAL"
    finally:
        hub.shutdown()
        proxy.shutdown()
    assert proxy_seen == []                       # the proxy never saw the secret
    assert len(hub_seen) == 1 and hub_seen[0][1] == "/api/v1/auth/service-token"
    assert SECRET.encode() in hub_seen[0][2]      # it reached the hub directly


def test_token_client_is_built_without_trust_env_or_redirects(tmp_path, monkeypatch):
    """Direct lock on the constructed client, whatever the (mock) transport hides."""
    built = []
    real = httpx.AsyncClient

    class Spy(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    get = provider(tmp_path, Hub())
    assert asyncio.run(get()) == "JWT1"
    assert len(built) == 1
    assert built[0].trust_env is False and built[0].follow_redirects is False
