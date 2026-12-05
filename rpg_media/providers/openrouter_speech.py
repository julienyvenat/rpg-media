"""OpenRouter's binary TTS API, with fail-closed cost verification."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re

import httpx

from .images import THIRD_PARTY, ProviderError
from .speech import SpeechProvider, SpeechRequest, SpeechResult, validate_audio


@dataclass(frozen=True)
class OpenRouterSpeechResult(SpeechResult):
    receipt_id: str = ""


def _amount(value, code):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ProviderError(code)
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ProviderError(code) from None
    if not amount.is_finite() or amount < 0:
        raise ProviderError(code)
    return amount


def _cost_error(code, cost, receipt_id, *, final=True):
    error = ProviderError(code)
    if cost is not None:
        error.cost_is_final = final
        if final:
            error.known_cost_usd = cost
            error.cost_amount = cost
        else:
            error.observed_cost_usd = cost
        error.cost_currency = "USD"
        error.receipt_id = receipt_id
    return error


class OpenRouterSpeechProvider(SpeechProvider):
    name = "openrouter-speech"
    BASE = "https://openrouter.ai/api/v1"
    JSON_LIMIT = 2 * 1024 * 1024

    def __init__(self, *, api_key, model, transport=None, free=True, max_bytes=20*1024*1024,
                 before_send=None, approved_limit_usd=None, remaining_budget_usd=None):
        if (not isinstance(model, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model)
                or ".." in model):
            raise ProviderError("invalid_model")
        if (not isinstance(api_key, str) or not api_key.strip()
                or any(ord(char) < 32 or ord(char) > 126 for char in api_key)
                or not isinstance(free, bool) or not isinstance(max_bytes, int)
                or isinstance(max_bytes, bool) or max_bytes < 1
                or before_send is not None and not callable(before_send)):
            raise ProviderError("provider_not_configured")
        self.api_key, self.model, self.transport = api_key, model, transport
        self.free, self.max_bytes = free, max_bytes
        self.before_send = before_send
        self.approved_limit_usd = approved_limit_usd
        self.remaining_budget_usd = remaining_budget_usd
        for value in (approved_limit_usd, remaining_budget_usd):
            if value is not None:
                _amount(value, "personal_key_limit_exceeded")
        # Job cache keys must distinguish free and user-funded routing.
        self.config_version = 1 if free else 2
        self.model_config_version = self.config_version

    def validate_format(self, request):
        if request.format != "mp3":
            raise ProviderError("unsupported_format")
        if not request.voice_id.strip():
            raise ProviderError("unsupported_voice")
        if len(request.text) > self.max_characters:
            raise ProviderError("speech_too_long")

    def cost_upper_bound(self, request):
        return Decimal("0") if self.free else None

    @staticmethod
    def _status(status):
        if status in (401, 403):
            raise ProviderError("provider_unauthorized")
        if status == 402:
            raise ProviderError("provider_payment_required")
        if status == 429:
            raise ProviderError("provider_rate_limited")
        if status != 200:
            raise ProviderError("provider_unavailable")

    async def _json(self, client, path, *, params=None, pending=False):
        async with client.stream("GET", self.BASE + path, params=params, extensions=THIRD_PARTY) as response:
            if pending and response.status_code == 404:
                return None
            self._status(response.status_code)
            if response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                raise ProviderError("invalid_provider_response")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > self.JSON_LIMIT:
                    raise ProviderError("provider_response_too_large")
        try:
            value = json.loads(raw, parse_float=Decimal)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, TypeError):
            raise ProviderError("invalid_provider_response") from None

    async def _preflight(self, client, request=None):
        catalogue = await self._json(client, "/models", params={"output_modalities": "speech"})
        models = catalogue.get("data")
        if not isinstance(models, list):
            raise ProviderError("invalid_provider_response")
        matches = [model for model in models if isinstance(model, dict) and model.get("id") == self.model]
        if len(matches) != 1:
            raise ProviderError("unsupported_model")
        model = matches[0]
        architecture = model.get("architecture")
        modalities = architecture.get("output_modalities") if isinstance(architecture, dict) else None
        if not isinstance(modalities, list) or "speech" not in modalities:
            raise ProviderError("unsupported_model")
        pricing = model.get("pricing")
        if not isinstance(pricing, dict) or not {"prompt", "completion", "request"}.issubset(pricing):
            raise ProviderError("cost_unknown")
        amounts = [_amount(value, "cost_unknown") for value in pricing.values()]
        if self.free and any(amount != 0 for amount in amounts):
            raise ProviderError("cost_not_free")
        voices = model.get("supported_voices")
        if request is not None and voices is not None and (not isinstance(voices, list) or request.voice_id not in voices):
            raise ProviderError("unsupported_voice")
        await self._key_budget(client)
        return modalities

    async def _key_budget(self, client):
        key_response = await self._json(client, "/key")
        key = key_response.get("data")
        code = "zero_budget_key_required" if self.free else "finite_budget_key_required"
        if not isinstance(key, dict):
            raise ProviderError(code)
        limit = _amount(key.get("limit"), code)
        if self.free:
            if limit != 0:
                raise ProviderError(code)
        else:
            remaining = _amount(key.get("limit_remaining"), code)
            if limit <= 0 or remaining <= 0:
                raise ProviderError(code)
            if (self.approved_limit_usd is not None
                    and limit > _amount(self.approved_limit_usd, "personal_key_limit_exceeded")):
                raise ProviderError("personal_key_limit_exceeded")
            if (self.remaining_budget_usd is not None
                    and remaining > _amount(self.remaining_budget_usd, "personal_key_limit_exceeded")):
                raise ProviderError("personal_key_limit_exceeded")

    async def validate_model(self):
        """Read-only capability, current pricing and key-budget preflight."""
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=httpx.Timeout(60, connect=10),
                follow_redirects=False, trust_env=False,
                headers={"Authorization": "Bearer " + self.api_key},
            ) as client:
                return await self._preflight(client)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("provider_unavailable") from None

    async def _receipt(self, client, receipt_id):
        known_cost = None
        for attempt in range(3):
            response = await self._json(client, "/generation", params={"id": receipt_id}, pending=True)
            if response is not None:
                receipt = response.get("data")
                if not isinstance(receipt, dict):
                    raise ProviderError("invalid_provider_response")
                if receipt.get("id") != receipt_id or receipt.get("model") != self.model:
                    raise ProviderError("invalid_provider_response")
                # Verified billing remains relevant even when generation failed.
                if receipt.get("total_cost") is not None:
                    known_cost = _amount(receipt["total_cost"], "cost_unknown")
                if receipt.get("cancelled") is True:
                    raise _cost_error("incomplete_generation", known_cost, receipt_id)
                finish = receipt.get("finish_reason", "stop")
                if finish is not None and finish not in ("stop", "completed"):
                    raise _cost_error("incomplete_generation", known_cost, receipt_id)
                if finish is not None and receipt.get("total_cost") is not None:
                    return known_cost
            if attempt < 2:
                await asyncio.sleep(0.05 * (attempt + 1))
        raise _cost_error("cost_unknown", known_cost, receipt_id, final=False)

    async def generate(self, request: SpeechRequest) -> OpenRouterSpeechResult:
        self.validate_format(request)
        cost = None
        receipt_id = ""
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=httpx.Timeout(60, connect=10),
                follow_redirects=False, trust_env=False,
                headers={"Authorization": "Bearer " + self.api_key},
            ) as client:
                await self._preflight(client, request)
                if not self.free:
                    # Read current key caps, then perform the final authorization check.
                    await self._key_budget(client)
                if self.before_send is not None:
                    await self.before_send()
                # No retry of this potentially billable POST, including on timeouts.
                async with client.stream("POST", self.BASE + "/audio/speech", json={
                    "model": self.model, "input": request.text,
                    "voice": request.voice_id, "response_format": "mp3",
                }, extensions=THIRD_PARTY) as response:
                    self._status(response.status_code)
                    mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    receipt_id = response.headers.get("x-generation-id", "")
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", receipt_id):
                        raise ProviderError("cost_unknown")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > self.max_bytes:
                            raise ProviderError("provider_response_too_large")
                audio = bytes(content)
                cost = await self._receipt(client, receipt_id)
                if self.free and cost != 0:
                    raise ProviderError("cost_not_free")
                if mime != "audio/mpeg":
                    raise ProviderError("invalid_audio")
                validate_audio(audio, "audio/mpeg")
            return OpenRouterSpeechResult(audio, "audio/mpeg", self.name, self.model, cost, receipt_id=receipt_id)
        except ProviderError as exc:
            if cost is not None:
                exc.cost_is_final = True
                exc.known_cost_usd = cost
                exc.cost_amount = cost
                exc.cost_currency = "USD"
                exc.receipt_id = receipt_id
            raise
        except Exception:
            raise _cost_error("provider_unavailable", cost, receipt_id) from None
