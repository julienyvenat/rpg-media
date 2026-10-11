import asyncio
import base64
from dataclasses import replace
import io
import json

import httpx
from PIL import Image
import pytest
from pydantic import ValidationError

from rpg_media.core.styles import FORMATS, Style, StyleCatalog
from rpg_media.providers.images import (
    FakeImageProvider, GeminiImageProvider, ImageRequest, OpenAIImageProvider,
    OpenRouterImageProvider, ProviderError,
)


def request(kind="portrait",size=64,**extra):
    return ImageRequest(type=kind,prompt="A red dragon",width=size,height=size,**extra)


def png(size):
    output=io.BytesIO()
    Image.new("RGB",(size,size),"red").save(output,format="PNG")
    return output.getvalue()


def test_fake_deterministic_and_grid_exact():
    provider=FakeImageProvider()
    req=request("battlemap",grid={"columns":4,"rows":4,"cell_size_px":16})
    first=asyncio.run(provider.generate(req))
    assert asyncio.run(provider.generate(req))==first
    assert provider.estimate(req)==0
    assert asyncio.run(provider.generate(req.model_copy(update={"prompt":"Different dragon"}))).content!=first.content
    with Image.open(io.BytesIO(first.content)) as image:
        assert image.size==(64,64)
        assert all(image.getpixel((x,3))==(0,0,0) for x in (0,16,32,48,63))
        assert all(image.getpixel((3,y))==(0,0,0) for y in (0,16,32,48,63))
        assert image.getpixel((3,3))!=(0,0,0)


@pytest.mark.parametrize("changes", [{"grid":None}, {"width":65}, {"grid":{"rows":4,"columns":3,"cell_size_px":16}}])
def test_invalid_battlemap(changes):
    values={"type":"battlemap","prompt":"map","width":64,"height":64,"grid":{"rows":4,"columns":4,"cell_size_px":16},**changes}
    with pytest.raises(ValidationError):
        ImageRequest(**values)


def test_universe_styles_formats_and_no_template_injection():
    style=Style("style/local",{"en":"Local","fr":"Local"},"Universe alpha: {prompt}",universe_ref="codex:universe/alpha")
    catalogue=StyleCatalog([style])
    req=request()
    applied,selected=catalogue.apply(req,"style/local","codex:universe/alpha")
    assert applied.prompt=="Universe alpha: A red dragon" and selected.version==1
    assert not any(s.id==style.id for s in catalogue.list("codex:universe/beta"))
    with pytest.raises(ProviderError,match="style_not_found"):
        catalogue.apply(req,"style/local","codex:universe/beta")
    for template in ("{prompt.__class__}","{secret}","{prompt!r}"):
        with pytest.raises(ProviderError):
            StyleCatalog([replace(style,prompt_template=template)])
    assert FORMATS["scene"]==(1536,1024) and FORMATS["battlemap"]==(1024,1024)


@pytest.mark.parametrize("modalities,expected", [(["image"],["image"]),(["text","image"],["image","text"])])
def test_openrouter_modalities_and_free_routing(modalities,expected):
    sent=[]
    encoded=base64.b64encode(png(64)).decode()
    def handle(req):
        sent.append(req)
        if req.method=="GET":
            return httpx.Response(200,json={"data":[{"id":"test/image:free","architecture":{"output_modalities":modalities},
                                                    "pricing":{"prompt":"0","completion":"0","request":"0","image":"0"}}]})
        return httpx.Response(200,json={"choices":[{"message":{"images":[{"image_url":{"url":"data:image/png;base64,"+encoded}}]}}],"usage":{"cost":0}})
    provider=OpenRouterImageProvider(model="test/image:free",api_key="SUPER_SECRET",transport=httpx.MockTransport(handle))
    result=asyncio.run(provider.generate(request()))
    body=json.loads(sent[1].content)
    assert body["modalities"]==expected
    assert body["provider"]["max_price"]=={"prompt":0,"completion":0,"image":0,"request":0}
    assert body["image_config"]["aspect_ratio"]=="1:1"
    assert result.cost_amount==0 and result.mime=="image/png"


def test_openrouter_paid_model_refused_before_generation():
    requests=[]
    def handle(req):
        requests.append(req)
        return httpx.Response(200,json={"data":[{"id":"test/image","architecture":{"output_modalities":["image"]},"pricing":{"prompt":"0.01"}}]})
    provider=OpenRouterImageProvider(model="test/image",api_key="SUPER_SECRET",transport=httpx.MockTransport(handle))
    with pytest.raises(ProviderError,match="cost_not_free"):
        asyncio.run(provider.generate(request()))
    assert len(requests)==1 and requests[0].method=="GET"


@pytest.mark.parametrize("pricing", [{}, {"prompt":"0"}, {"prompt":"0","completion":"0","image":"0"}])
def test_openrouter_unknown_prices_refused_before_generation(pricing):
    calls=[]
    def handle(req):
        calls.append(req)
        return httpx.Response(200,json={"data":[{"id":"test/image","architecture":{"output_modalities":["image"]},"pricing":pricing}]})
    provider=OpenRouterImageProvider(model="test/image",api_key="key",transport=httpx.MockTransport(handle))
    with pytest.raises(ProviderError,match="cost_not_free"):
        asyncio.run(provider.generate(request()))
    assert [req.method for req in calls]==["GET"]


@pytest.mark.parametrize("usage", [None, {}, {"cost":None}])
def test_openrouter_unknown_actual_cost_never_becomes_zero(usage):
    def handle(req):
        if req.method=="GET":
            return httpx.Response(200,json={"data":[{"id":"test/image","architecture":{"output_modalities":["image"]},
                "pricing":{key:"0" for key in ("prompt","completion","request","image")}}]})
        return httpx.Response(200,json={"choices":[{"message":{"images":[{"image_url":{"url":"data:image/png;base64,"+base64.b64encode(png(64)).decode()}}]}}],"usage":usage})
    provider=OpenRouterImageProvider(model="test/image",api_key="key",transport=httpx.MockTransport(handle))
    with pytest.raises(ProviderError,match="cost_unknown"):
        asyncio.run(provider.generate(request()))


def test_openai_and_gemini_requests_and_binary_results():
    encoded=base64.b64encode(png(1024)).decode()
    seen=[]
    def handle(req):
        seen.append(req)
        if req.url.host=="api.openai.com":
            return httpx.Response(200,json={"data":[{"b64_json":encoded}]})
        return httpx.Response(200,json={"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":encoded}}]}}]})
    transport=httpx.MockTransport(handle)
    for provider in (OpenAIImageProvider(model="configured-image-model",api_key="SUPER_SECRET",transport=transport),
                     GeminiImageProvider(model="configured-image-model",api_key="SUPER_SECRET",transport=transport)):
        result=asyncio.run(provider.generate(request(size=1024)))
        assert result.mime=="image/png" and result.cost_amount is None
        assert Image.open(io.BytesIO(result.content)).size==(1024,1024)
    assert json.loads(seen[0].content)["size"]=="1024x1024"
    assert json.loads(seen[1].content)["generationConfig"]["responseModalities"]==["IMAGE"]
    assert "SUPER_SECRET" not in str(seen[1].url)


@pytest.mark.parametrize("status,code",[(401,"provider_unauthorized"),(429,"provider_rate_limited"),(500,"provider_unavailable")])
def test_provider_errors_never_expose_keys_or_bodies(status,code):
    provider=OpenAIImageProvider(model="configured-image-model",api_key="SUPER_SECRET",
                                transport=httpx.MockTransport(lambda req:httpx.Response(status,text="SUPER_SECRET internal provider body")))
    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.generate(request(size=1024)))
    assert str(caught.value)==code and "SUPER_SECRET" not in repr(caught.value)


def test_unsupported_format_rejected_before_paid_call():
    def fail(req):
        pytest.fail("Network must not be called")
    provider=OpenAIImageProvider(model="configured-image-model",api_key="key",transport=httpx.MockTransport(fail))
    with pytest.raises(ProviderError,match="unsupported_format"):
        asyncio.run(provider.generate(request()))


def test_provider_image_size_mismatch_and_malformed_response():
    for payload in ({"data":[{"b64_json":base64.b64encode(png(64)).decode()}]}, {"data":[{"b64_json":"not-base64"}]}, {}):
        provider=OpenAIImageProvider(model="configured-image-model",api_key="key",transport=httpx.MockTransport(lambda req:httpx.Response(200,json=payload)))
        with pytest.raises(ProviderError):
            asyncio.run(provider.generate(request(size=1024)))


@pytest.mark.parametrize("url", ["http://cdn.example/image.png","https://127.0.0.1/image.png", "https://evil.example/image.png", "https://user:password@cdn.example/image.png"])
def test_remote_image_url_denied_without_network(url):
    provider=OpenAIImageProvider(model="configured-image-model",api_key="SUPER_SECRET",download_hosts=("cdn.example",))
    with pytest.raises(ProviderError,match="unsafe_image_url"):
        asyncio.run(provider.image_reference(url))


def test_download_pins_public_ip_and_never_sends_credentials(monkeypatch):
    import rpg_media.providers.images as images
    monkeypatch.setattr(images.socket,"getaddrinfo",lambda *args,**kwargs:[(2,1,6,"",("8.8.8.8",443))])
    captured=[]
    def handle(req):
        captured.append(req)
        return httpx.Response(200,headers={"content-type":"image/png"},content=png(64))
    provider=OpenAIImageProvider(model="configured-image-model",api_key="SUPER_SECRET",download_hosts=("cdn.example",),transport=httpx.MockTransport(handle))
    assert asyncio.run(provider.image_reference("https://cdn.example/image.png"))==png(64)
    req=captured[0]
    assert req.url.host=="8.8.8.8" and req.headers["host"]=="cdn.example"
    assert req.extensions["sni_hostname"]=="cdn.example" and "authorization" not in req.headers
    monkeypatch.setattr(images.socket,"getaddrinfo",lambda *args,**kwargs:[(2,1,6,"",("127.0.0.1",443))])
    with pytest.raises(ProviderError,match="unsafe_image_url"):
        asyncio.run(provider.image_reference("https://cdn.example/image.png"))
    assert len(captured)==1
