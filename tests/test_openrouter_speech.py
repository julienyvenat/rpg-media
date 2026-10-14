import asyncio
from decimal import Decimal
import json
from pathlib import Path

import httpx
import pytest

from rpg_media.providers.images import ProviderError
from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
from rpg_media.providers.speech import SpeechRequest


MODEL = "test/voice"
AUDIO = Path(__file__).with_name("fixtures").joinpath("silence.mp3").read_bytes()


def request(**kwargs):
    return SpeechRequest(text="Bonjour…\n  é !", lang="fr", voice_id="Kore", **kwargs)


def setup(*, free=True, pricing=None, key=None, receipt=None, audio=AUDIO,
          mime="audio/mpeg", generation_id="gen-voice", status=200, max_bytes=20*1024*1024,
          outputs=None, timeout=False, pending=0):
    calls = []
    retries = [pending]
    def handler(req):
        calls.append(req)
        assert req.url.host == "openrouter.ai"
        assert req.headers["authorization"] == "Bearer SUPER_SECRET"
        if req.url.path.endswith("/models"):
            assert req.url.params["output_modalities"] == "speech"
            return httpx.Response(200, json={"data": [{"id": MODEL,
                "architecture": {"output_modalities": ["speech"] if outputs is None else outputs},
                "pricing": pricing if pricing is not None else {"prompt": "0", "completion": "0", "request": "0"}}]})
        if req.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": key if key is not None else {"limit": 0 if free else 5, "limit_remaining": 5}})
        if req.url.path.endswith("/audio/speech"):
            if timeout:
                raise httpx.ReadTimeout("SUPER_SECRET PRIVATE_TEXT", request=req)
            headers = {"content-type": mime}
            if generation_id is not None:
                headers["x-generation-id"] = generation_id
            return httpx.Response(status, content=audio, headers=headers)
        assert req.url.path.endswith("/generation")
        assert req.url.params["id"] == "gen-voice"
        if retries[0]:
            retries[0] -= 1
            return httpx.Response(404)
        return httpx.Response(200, json={"data": receipt if receipt is not None else
            {"id": "gen-voice", "model": MODEL, "total_cost": 0 if free else "0.012", "finish_reason": "stop"}})
    provider = OpenRouterSpeechProvider(api_key="SUPER_SECRET", model=MODEL,
        free=free, transport=httpx.MockTransport(handler), max_bytes=max_bytes)
    return provider, calls


def run(provider, value=None):
    return asyncio.run(provider.generate(value if value is not None else request()))


def test_free_raw_mp3_preserves_input_voice_and_receipt():
    provider, calls = setup()
    value = request()
    result = run(provider, value)
    assert result.content == AUDIO and result.mime == "audio/mpeg"
    assert result.cost_amount == Decimal("0") and result.receipt_id == "gen-voice"
    assert result.model == MODEL and result.provider == "openrouter-speech"
    body = json.loads(next(call.content for call in calls if call.method == "POST"))
    assert body == {"model": MODEL, "input": value.text, "voice": "Kore", "response_format": "mp3"}
    assert value.lang == "fr" and provider.cost_upper_bound(value) == 0
    assert len(calls) == 4


def test_paid_receipt_verified_and_no_guaranteed_cost_bound():
    provider, calls = setup(free=False, pricing={"prompt": "0.001", "completion": "0", "request": "0"})
    assert run(provider).cost_amount == Decimal("0.012")
    assert provider.cost_upper_bound(request()) is None
    assert provider.config_version != setup()[0].config_version
    assert len([call for call in calls if call.method == "POST"]) == 1


def test_model_validation_is_read_only_and_default_voice_sent_explicitly():
    provider, calls = setup()
    assert asyncio.run(provider.validate_model()) == ["speech"]
    assert len(calls) == 2 and all(call.method == "GET" for call in calls)
    run(provider, SpeechRequest(text="Hello!", lang="en"))
    body = json.loads(next(call.content for call in calls if call.method == "POST"))
    assert body["input"] == "Hello!" and body["voice"] == "alloy"


@pytest.mark.parametrize("kwargs,code", [
    ({"key": {"limit": 1}}, "zero_budget_key_required"),
    ({"key": {"limit": None}}, "zero_budget_key_required"),
    ({"pricing": {"prompt": "1", "completion": "0", "request": "0"}}, "cost_not_free"),
    ({"pricing": {"prompt": "0", "completion": "0"}}, "cost_unknown"),
    ({"pricing": {"prompt": "NaN", "completion": "0", "request": "0"}}, "cost_unknown"),
    ({"outputs": ["audio"]}, "unsupported_model"),
    ({"free": False, "key": {"limit": None, "limit_remaining": 5}}, "finite_budget_key_required"),
    ({"free": False, "key": {"limit": 5, "limit_remaining": 0}}, "finite_budget_key_required"),
])
def test_preflight_refuses_before_billable_post(kwargs, code):
    provider, calls = setup(**kwargs)
    with pytest.raises(ProviderError, match=code):
        run(provider)
    assert not any(call.method == "POST" for call in calls)


@pytest.mark.parametrize("receipt,code", [
    ({"id": "gen-wrong", "model": MODEL, "total_cost": 0}, "invalid_provider_response"),
    ({"id": "gen-voice", "model": "other/model", "total_cost": 0}, "invalid_provider_response"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": "NaN"}, "cost_unknown"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": "Infinity"}, "cost_unknown"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": -1}, "cost_unknown"),
    ({"id": "gen-voice", "model": MODEL}, "cost_unknown"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": "0.1"}, "cost_not_free"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": 0, "cancelled": True}, "incomplete_generation"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": 0, "finish_reason": "error"}, "incomplete_generation"),
    ({"id": "gen-voice", "model": MODEL, "total_cost": 0, "finish_reason": None}, "cost_unknown"),
])
def test_receipt_failure_never_returns_audio_or_retries_post(receipt, code):
    provider, calls = setup(receipt=receipt)
    with pytest.raises(ProviderError, match=code):
        run(provider)
    assert len([call for call in calls if call.method == "POST"]) == 1


def test_pending_receipt_retries_only_read_requests_bounded():
    provider, calls = setup(pending=2)
    assert run(provider).cost_amount == 0
    assert len([call for call in calls if call.url.path.endswith("/generation")]) == 3
    provider, calls = setup(pending=10)
    with pytest.raises(ProviderError, match="cost_unknown"):
        run(provider)
    assert len([call for call in calls if call.url.path.endswith("/generation")]) == 3
    assert len([call for call in calls if call.method == "POST"]) == 1


@pytest.mark.parametrize("kwargs,code", [
    ({"generation_id": None}, "cost_unknown"),
    ({"generation_id": "https://private.test/?secret"}, "cost_unknown"),
    ({"status": 402}, "provider_payment_required"),
    ({"status": 429}, "provider_rate_limited"),
    ({"status": 401}, "provider_unauthorized"),
    ({"status": 302}, "provider_unavailable"),
    ({"timeout": True}, "provider_unavailable"),
    ({"max_bytes": 10}, "provider_response_too_large"),
    ({"audio": b"ID3PRIVATE_TEXT"}, "invalid_audio"),
    ({"mime": "audio/wav"}, "invalid_audio"),
])
def test_binary_failures_sanitize_secrets_and_do_not_retry(kwargs, code):
    provider, calls = setup(**kwargs)
    with pytest.raises(ProviderError, match=code) as exc:
        run(provider)
    assert "SUPER_SECRET" not in str(exc.value) and "PRIVATE_TEXT" not in str(exc.value)
    assert len([call for call in calls if call.method == "POST"]) == 1
    if code != "invalid_audio":
        assert not any(call.url.path.endswith("/generation") for call in calls)


@pytest.mark.parametrize("value,code", [
    (request(format="wav"), "unsupported_format"),
    (SpeechRequest(text="bonjour", voice_id="  "), "unsupported_voice"),
    (SpeechRequest(text="x"*4097, voice_id="Kore"), "speech_too_long"),
])
def test_local_validation_performs_no_requests(value, code):
    provider, calls = setup()
    with pytest.raises(ProviderError, match=code):
        run(provider, value)
    assert calls == []


def test_concurrent_calls_keep_receipts_on_results():
    async def check():
        def handler(req):
            if req.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": MODEL,
                    "architecture": {"output_modalities": ["speech"]},
                    "pricing": {"prompt": "0", "completion": "0", "request": "0"}}]})
            if req.url.path.endswith("/key"):
                return httpx.Response(200, json={"data": {"limit": 0}})
            if req.method == "POST":
                ident = "gen-" + json.loads(req.content)["input"]
                return httpx.Response(200, content=AUDIO,
                    headers={"content-type": "audio/mpeg", "x-generation-id": ident})
            return httpx.Response(200, json={"data": {"id": req.url.params["id"], "model": MODEL, "total_cost": 0}})
        provider = OpenRouterSpeechProvider(api_key="secret", model=MODEL, transport=httpx.MockTransport(handler))
        results = await asyncio.gather(provider.generate(SpeechRequest(text="first")), provider.generate(SpeechRequest(text="second")))
        assert [result.receipt_id for result in results] == ["gen-first", "gen-second"]
        assert not hasattr(provider, "last_receipt")
    asyncio.run(check())


@pytest.mark.parametrize("code", ["personal_profile_revoked", "forbidden"])
def test_before_send_revocation_after_preflight_emits_no_post(code):
    provider, calls = setup(free=False)
    async def before_send():
        assert [call.url.path for call in calls] == ["/api/v1/models", "/api/v1/key", "/api/v1/key"]
        raise ProviderError(code)
    provider.before_send = before_send
    with pytest.raises(ProviderError, match=code):
        run(provider)
    assert not any(call.method == "POST" for call in calls)


@pytest.mark.parametrize("kwargs", [{"audio": b"corrupt"}, {"mime": "text/html"}])
def test_known_receipt_cost_retained_on_invalid_paid_audio(kwargs):
    provider, calls = setup(free=False, **kwargs)
    with pytest.raises(ProviderError, match="invalid_audio") as exc:
        run(provider)
    assert exc.value.known_cost_usd == Decimal("0.012")
    assert exc.value.cost_amount == Decimal("0.012") and exc.value.cost_currency == "USD"
    assert exc.value.receipt_id == "gen-voice"
    assert len([call for call in calls if call.method == "POST"]) == 1


def test_free_overspend_retains_verified_cost_on_error():
    provider, _ = setup(receipt={"id": "gen-voice", "model": MODEL, "total_cost": "0.2"})
    with pytest.raises(ProviderError, match="cost_not_free") as exc:
        run(provider)
    assert exc.value.known_cost_usd == Decimal("0.2")
    assert exc.value.receipt_id == "gen-voice"


@pytest.mark.parametrize("finish", [{"finish_reason": "error"}, {"cancelled": True}])
@pytest.mark.parametrize("free", [False, True])
def test_incomplete_generation_keeps_verified_receipt_cost(finish, free):
    provider, calls = setup(free=free, receipt={"id": "gen-voice", "model": MODEL, "total_cost": "0.4", **finish})
    with pytest.raises(ProviderError) as exc:
        run(provider)
    assert exc.value.code in ("incomplete_generation", "cost_unknown")
    assert exc.value.known_cost_usd == Decimal("0.4")
    assert exc.value.cost_is_final is True
    assert exc.value.cost_amount == Decimal("0.4") and exc.value.cost_currency == "USD"
    assert exc.value.receipt_id == "gen-voice"
    assert len([call for call in calls if call.method == "POST"]) == 1


def test_pending_receipt_amount_is_observed_not_final():
    provider, calls = setup(free=False, receipt={"id": "gen-voice", "model": MODEL,
        "total_cost": "0.1", "finish_reason": None})
    with pytest.raises(ProviderError, match="cost_unknown") as exc:
        run(provider)
    assert exc.value.cost_is_final is False
    assert exc.value.observed_cost_usd == Decimal("0.1")
    assert exc.value.receipt_id == "gen-voice" and exc.value.cost_currency == "USD"
    assert not hasattr(exc.value, "known_cost_usd") and not hasattr(exc.value, "cost_amount")
    assert len([call for call in calls if call.url.path.endswith("/generation")]) == 3
    assert len([call for call in calls if call.method == "POST"]) == 1


@pytest.mark.parametrize("receipt", [
    {"id": "gen-wrong", "model": MODEL, "total_cost": "0.4", "finish_reason": "error"},
    {"id": "gen-voice", "model": "other/model", "total_cost": "0.4", "finish_reason": "error"},
    {"id": "gen-voice", "model": MODEL, "total_cost": "NaN", "finish_reason": "error"},
    {"id": "gen-voice", "model": MODEL, "finish_reason": "error"},
])
def test_unverified_failed_receipt_does_not_assert_known_cost(receipt):
    provider, _ = setup(free=False, receipt=receipt)
    with pytest.raises(ProviderError) as exc:
        run(provider)
    assert not hasattr(exc.value, "known_cost_usd")
    assert not hasattr(exc.value, "cost_amount")


@pytest.mark.parametrize("approved,remaining", [("4", "5"), ("5", "4"), ("5", "0"), ("NaN", "5")])
def test_paid_key_caps_above_profile_or_remaining_segment_budget_refuse_before_post(approved, remaining):
    provider, calls = setup(free=False)
    provider.approved_limit_usd = Decimal(approved)
    provider.remaining_budget_usd = Decimal(remaining)
    with pytest.raises(ProviderError, match="personal_key_limit_exceeded"):
        run(provider)
    assert not any(call.method == "POST" for call in calls)


def test_profile_read_only_validation_checks_key_cap():
    provider, calls = setup(free=False)
    provider.approved_limit_usd = Decimal("4")
    provider.remaining_budget_usd = Decimal("4")
    with pytest.raises(ProviderError, match="personal_key_limit_exceeded"):
        asyncio.run(provider.validate_model())
    assert all(call.method == "GET" for call in calls)


def test_paid_key_is_rechecked_before_final_callback_and_post():
    key_calls = [0]
    calls = []
    def handler(req):
        calls.append(req)
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": MODEL,
                "architecture": {"output_modalities": ["speech"]},
                "pricing": {"prompt": "0.1", "completion": "0", "request": "0"}}]})
        assert req.url.path.endswith("/key")
        key_calls[0] += 1
        return httpx.Response(200, json={"data": {"limit": 20 if key_calls[0] > 1 else 5, "limit_remaining": 5}})
    async def before_send():
        pytest.fail("Oversized remote key cap must stop before final authorization and POST")
    provider = OpenRouterSpeechProvider(api_key="secret", model=MODEL, free=False,
        transport=httpx.MockTransport(handler), before_send=before_send,
        approved_limit_usd=Decimal("5"), remaining_budget_usd=Decimal("5"))
    with pytest.raises(ProviderError, match="personal_key_limit_exceeded"):
        run(provider)
    assert len([call for call in calls if call.url.path.endswith("/key")]) == 2
    assert not any(call.method == "POST" for call in calls)
