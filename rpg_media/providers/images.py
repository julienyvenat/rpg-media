from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import ipaddress
import json
import math
from math import gcd
import re
import socket
from typing import Literal

import httpx
from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from rpg_media.core.observability import NO_REQUEST_ID

# Third-party AI providers and their result URLs never receive our request id.
THIRD_PARTY = {NO_REQUEST_ID: True}


class ProviderError(ValueError):
    def __init__(self, code="provider_unavailable"):
        self.code = code
        super().__init__(code)


def omit_none(data, keys):
    """Optional fields added later stay out of dumps when unused, so existing job fingerprints do not change."""
    for key in keys:
        if data.get(key) is None:
            data.pop(key, None)
    return data


class Grid(BaseModel):
    model_config = ConfigDict(extra="forbid")
    columns: int = Field(ge=1, le=128)
    rows: int = Field(ge=1, le=128)
    cell_size_px: int = Field(ge=16, le=256)


PROMPT_MAX = 10000


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # "map" : carte d'un univers (codex, CDC « Créer un univers par chat », lot 6), vue de dessus sans grille.
    type: Literal["portrait", "scene", "battlemap", "cover", "map", "item"]
    prompt: str = Field(min_length=1, max_length=PROMPT_MAX)
    width: int = Field(ge=16, le=2048)
    height: int = Field(ge=16, le=2048)
    lang: Literal["en", "fr"] = "en"
    grid: Grid | None = None
    # Graine du fournisseur local : une graine différente est un autre candidat (absente si non fournie).
    seed: int | None = Field(default=None, ge=0, le=2**31-1)

    @model_serializer(mode="wrap")
    def omit_unused_seed(self, handler):
        return omit_none(handler(self), ("seed",))

    @model_validator(mode="after")
    def valid_grid(self):
        if self.type == "battlemap":
            if self.grid is None or self.width != self.height:
                raise ValueError("Battlemap requires square image and grid")
            if (self.grid.columns*self.grid.cell_size_px != self.width
                    or self.grid.rows*self.grid.cell_size_px != self.height):
                raise ValueError("Grid dimensions must match image")
        elif self.grid:
            raise ValueError("Grid is only supported on battlemaps")
        return self


@dataclass(frozen=True)
class ImageResult:
    content: bytes
    mime: str
    provider: str
    model: str
    cost_amount: Decimal | None
    cost_currency: str = "USD"


class ImageProvider(ABC):
    name: str
    model: str
    estimated_cost: Decimal | None = None
    config_version = 1
    supported_sizes = ((1024,1024),(1536,1024),(1024,1536))

    def estimate(self, request: ImageRequest) -> Decimal | None:
        return self.estimated_cost

    def cost_upper_bound(self, request: ImageRequest) -> Decimal | None:
        # An estimate is insufficient to authorize a billable request.
        return None

    def validate_format(self, request):
        if self.supported_sizes is not None and (request.width,request.height) not in self.supported_sizes:
            raise ProviderError("unsupported_format")

    @abstractmethod
    async def generate(self, request: ImageRequest) -> ImageResult:
        raise NotImplementedError


def aspect_ratio(request):
    divisor = gcd(request.width,request.height)
    return f"{request.width//divisor}:{request.height//divisor}"


def finish_image(content: bytes, request: ImageRequest) -> bytes:
    try:
        with Image.open(io.BytesIO(content)) as original:
            if original.format not in ("PNG", "JPEG") or original.size != (request.width,request.height):
                raise ProviderError("unsupported_format")
            original.load()
            picture = original.convert("RGB")
        if request.grid:
            drawing = ImageDraw.Draw(picture)
            for x in range(0, request.width, request.grid.cell_size_px):
                drawing.line((x,0,x,request.height-1), fill="black", width=1)
            for y in range(0, request.height, request.grid.cell_size_px):
                drawing.line((0,y,request.width-1,y), fill="black", width=1)
            drawing.line((request.width-1,0,request.width-1,request.height-1),fill="black")
            drawing.line((0,request.height-1,request.width-1,request.height-1),fill="black")
        result = io.BytesIO()
        picture.save(result,format="PNG")
        return result.getvalue()
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("invalid_image") from None


class FakeImageProvider(ImageProvider):
    name = "fake"
    model = "deterministic-v1"
    estimated_cost = Decimal("0")
    supported_sizes = None

    def cost_upper_bound(self, request):
        return Decimal("0")

    async def generate(self, request):
        digest = hashlib.sha256(request.model_dump_json().encode()).digest()
        picture = Image.new("RGB",(request.width,request.height),tuple(digest[:3]))
        image = io.BytesIO()
        picture.save(image,format="PNG")
        return ImageResult(finish_image(image.getvalue(),request), "image/png",self.name,self.model,Decimal("0"))


class RemoteImageProvider(ImageProvider):
    def __init__(self, *, model: str, api_key: str, transport=None, estimated_cost: Decimal | None = None,
                 download_hosts: tuple[str, ...] = (), max_bytes: int = 20*1024*1024):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}",model) or ".." in model:
            raise ProviderError("invalid_model")
        if not api_key or max_bytes <= 0:
            raise ProviderError("provider_not_configured")
        if estimated_cost is not None and (not estimated_cost.is_finite() or estimated_cost < 0):
            raise ProviderError("invalid_cost")
        self.model,self.api_key,self.transport = model,api_key,transport
        self.estimated_cost,self.download_hosts,self.max_bytes = estimated_cost,download_hosts,max_bytes

    async def json_request(self, method, url, *, headers=None, body=None):
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=60, follow_redirects=False,trust_env=False) as client:
                async with client.stream(method,url,headers=headers,json=body,extensions=THIRD_PARTY) as response:
                    if response.status_code == 429:
                        raise ProviderError("provider_rate_limited")
                    if response.status_code in (401,403):
                        raise ProviderError("provider_unauthorized")
                    if response.status_code != 200:
                        raise ProviderError()
                    output = bytearray()
                    async for chunk in response.aiter_bytes():
                        output.extend(chunk)
                        if len(output) > self.max_bytes*2:
                            raise ProviderError("provider_response_too_large")
            return json.loads(output, parse_float=Decimal)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError() from None

    def decoded(self, value):
        try:
            if not isinstance(value,str) or len(value) > self.max_bytes*2:
                raise ProviderError("provider_response_too_large")
            result = base64.b64decode(value,validate=True)
            if not result or len(result) > self.max_bytes:
                raise ProviderError("provider_response_too_large")
            return result
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_image") from None

    async def image_reference(self, value):
        if value.startswith("data:"):
            prefix,encoded = value.split(",",1)
            if prefix not in ("data:image/png;base64","data:image/jpeg;base64"):
                raise ProviderError("unsupported_format")
            return self.decoded(encoded)
        try:
            url = httpx.URL(value)
            if (url.scheme != "https" or url.host not in self.download_hosts
                    or url.port not in (None,443) or url.userinfo or url.fragment):
                raise ProviderError("unsafe_image_url")
            addresses = await asyncio.to_thread(socket.getaddrinfo,url.host,443,type=socket.SOCK_STREAM)
            ips = {entry[4][0] for entry in addresses}
            if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
                raise ProviderError("unsafe_image_url")
            # Pin the validated IP, retaining TLS hostname and Host, to avoid DNS rebinding.
            target = url.copy_with(host=sorted(ips)[0])
            async with httpx.AsyncClient(transport=self.transport,timeout=15,follow_redirects=False,trust_env=False) as client:
                async with client.stream("GET",target,headers={"Host":url.host},extensions={"sni_hostname":url.host,**THIRD_PARTY}) as response:
                    if response.status_code != 200 or response.headers.get("content-type","").split(";")[0] not in ("image/png","image/jpeg"):
                        raise ProviderError("invalid_image")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > self.max_bytes:
                            raise ProviderError("provider_response_too_large")
            return bytes(data)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("unsafe_image_url") from None


class OpenRouterImageProvider(RemoteImageProvider):
    name = "openrouter"
    estimated_cost = Decimal("0")
    supported_sizes = None

    def cost_upper_bound(self, request):
        # generate rechecks the catalogue and forces all four prices to zero.
        return Decimal("0")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.estimated_cost = Decimal("0")

    async def validate_free_model(self):
        try:
            catalogue = await self.json_request("GET","https://openrouter.ai/api/v1/models?output_modalities=image")
            model = next(m for m in catalogue["data"] if m["id"] == self.model)
            modalities = model["architecture"]["output_modalities"]
            if "image" not in modalities:
                raise ProviderError("unsupported_model")
            pricing = model["pricing"]
            required_prices = {"prompt", "completion", "request", "image"}
            if (not isinstance(pricing, dict) or not required_prices.issubset(pricing)
                    or any(Decimal(str(value)) != 0 for value in pricing.values())):
                raise ProviderError("cost_not_free")
            return modalities
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_provider_response") from None

    async def generate(self, request):
        try:
            modalities = await self.validate_free_model()
            body = {"model":self.model,"messages":[{"role":"user","content":request.prompt}],
                    "modalities":["image"] if "text" not in modalities else ["image","text"],
                    "image_config":{"aspect_ratio":aspect_ratio(request)},
                    "provider":{"allow_fallbacks":False,"max_price":{"prompt":0,"completion":0,"request":0,"image":0}}}
            callback = getattr(self, "before_send", None)
            if callback:
                await callback()
            result = await self.json_request("POST","https://openrouter.ai/api/v1/chat/completions",
                                             headers={"Authorization":"Bearer "+self.api_key},body=body)
            value = result["choices"][0]["message"]["images"][0]["image_url"]["url"]
            usage = result.get("usage")
            if not isinstance(usage, dict) or usage.get("cost") is None:
                raise ProviderError("cost_unknown")
            cost = Decimal(str(usage["cost"]))
            if cost != 0:
                raise ProviderError("cost_not_free")
            return ImageResult(finish_image(await self.image_reference(value),request),"image/png",self.name,self.model,cost)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_provider_response") from None


class OpenAIImageProvider(RemoteImageProvider):
    name = "openai"

    async def generate(self, request):
        self.validate_format(request)
        try:
            result = await self.json_request("POST","https://api.openai.com/v1/images/generations",
                headers={"Authorization":"Bearer "+self.api_key},
                body={"model":self.model,"prompt":request.prompt,"n":1,"size":f"{request.width}x{request.height}","output_format":"png"})
            content = self.decoded(result["data"][0]["b64_json"])
            return ImageResult(finish_image(content,request),"image/png",self.name,self.model,None)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_provider_response") from None


class GeminiImageProvider(RemoteImageProvider):
    name = "gemini"
    supported_sizes = ((1024,1024),)

    async def generate(self, request):
        self.validate_format(request)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,199}",self.model):
            raise ProviderError("invalid_model")
        try:
            result = await self.json_request("POST",f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
                headers={"x-goog-api-key":self.api_key},body={"contents":[{"parts":[{"text":request.prompt}]}],
                    "generationConfig":{"responseModalities":["IMAGE"],"imageConfig":{"aspectRatio":aspect_ratio(request)}}})
            part = next(p["inlineData"] for p in result["candidates"][0]["content"]["parts"] if "inlineData" in p)
            if part["mimeType"] not in ("image/png","image/jpeg"):
                raise ProviderError("unsupported_format")
            return ImageResult(finish_image(self.decoded(part["data"]),request),"image/png",self.name,self.model,None)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_provider_response") from None


CLOUDFLARE_MODEL = "@cf/black-forest-labs/flux-2-klein-4b"


def cloudflare_neurons(width, height):
    """Neurons facturés par Workers AI pour un portrait FLUX.2 klein 4B : 104,20 par mégapixel de sortie, un au moins."""
    return math.ceil(max(1, width*height/1e6)*104.20)


class CloudflareImageProvider(RemoteImageProvider):
    """FLUX.2 klein 4B sur l'offre gratuite de Workers AI (YVE-495) : coût nul, borné par le quota de neurons du jour,
    que la file de jobs compte (`CloudflareNeurons`) avant chaque appel. Cloudflare remet le quota à zéro à 00:00 UTC."""
    name = "cloudflare"
    estimated_cost = Decimal("0")

    def __init__(self, *, account_id: str, api_token: str, daily_neurons: int = 10000, transport=None):
        # Jamais au-delà de l'allocation gratuite : sur un compte Workers Paid, le dépassement serait facturé.
        if not re.fullmatch(r"[a-f0-9]{32}", account_id or "") or not 0 < daily_neurons <= 10000:
            raise ProviderError("provider_not_configured")
        super().__init__(model="flux-2-klein-4b", api_key=api_token, transport=transport)
        self.model, self.account_id, self.daily_neurons = CLOUDFLARE_MODEL, account_id, daily_neurons

    def cost_upper_bound(self, request):
        return Decimal("0")

    def neurons(self, request):
        return cloudflare_neurons(request.width, request.height)

    async def generate(self, request):
        self.validate_format(request)
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{self.model}"
        # Le modèle n'accepte que du multipart/form-data, valeurs en texte.
        fields = {"prompt": request.prompt, "width": str(request.width), "height": str(request.height)}
        if request.seed is not None:
            fields["seed"] = str(request.seed)
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=60, follow_redirects=False, trust_env=False) as client:
                async with client.stream("POST", url, headers={"Authorization": "Bearer "+self.api_key},
                                         files={name: (None, value) for name, value in fields.items()},
                                         extensions=THIRD_PARTY) as response:
                    output = bytearray()
                    async for chunk in response.aiter_bytes():
                        output.extend(chunk)
                        if len(output) > self.max_bytes*2:
                            raise ProviderError("provider_response_too_large")
            if response.status_code != 200:
                try:
                    codes = {error.get("code") for error in json.loads(output).get("errors") or ()}
                except Exception:
                    codes = set()
                if 4006 in codes:  # allocation gratuite du jour épuisée
                    raise ProviderError("daily_quota_exhausted")
                if response.status_code == 429:
                    raise ProviderError("provider_rate_limited")
                if response.status_code in (401, 403):
                    raise ProviderError("provider_unauthorized")
                raise ProviderError()
            result = json.loads(output)
            if result.get("success") is not True:
                raise ProviderError("invalid_provider_response")
            content = self.decoded(result["result"]["image"])
            return ImageResult(finish_image(content, request), "image/png", self.name, self.model, Decimal("0"))
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("invalid_provider_response") from None
