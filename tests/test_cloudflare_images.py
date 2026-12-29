"""YVE-495, lot 1 : portraits FLUX.2 klein sur l'offre gratuite de Cloudflare Workers AI, compteur du quota du jour
(neurons, remis à zéro à 00:00 UTC), repli sur le PC local puis refus clair jusqu'au lendemain."""
import asyncio
import base64
import io

import httpx
import pytest
from PIL import Image
from sqlmodel import Session, select

from rpg_media.core import jobs as jobs_module
from rpg_media.core.jobs import Generation, JobError, JobQueue
from rpg_media.core.models import CloudflareNeurons
from rpg_media.providers.images import CloudflareImageProvider, ImageRequest, ProviderError, cloudflare_neurons
from rpg_media.providers.registry import ProviderRegistry, configured_providers
from .test_local_gpu import OWNER, Gpu, done, membership, run, store  # noqa: F401  (fixture)

ACCOUNT = "0123456789abcdef0123456789abcdef"
TOKEN = "CF_SECRET_TOKEN"  # gitleaks:allow


def png(width, height):
    output = io.BytesIO()
    Image.new("RGB", (width, height), (40, 50, 60)).save(output, format="PNG")
    return output.getvalue()


class Cloudflare:
    """Workers AI : POST multipart sur /ai/run/@cf/black-forest-labs/flux-2-klein-4b -> {"result":{"image":base64}}."""
    def __init__(self, reply=None):
        self.requests, self.reply = [], reply

    def __call__(self, request):
        self.requests.append(request)
        if self.reply is not None:
            return self.reply
        fields = form(request)
        image = base64.b64encode(png(int(fields["width"]), int(fields["height"]))).decode()
        return httpx.Response(200, json={"success": True, "result": {"image": image}})

    def provider(self, **kwargs):
        return CloudflareImageProvider(account_id=ACCOUNT, api_token=TOKEN, transport=httpx.MockTransport(self), **kwargs)


def form(request):
    """Champs texte d'un corps multipart (assez pour les tests)."""
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    fields = {}
    for part in request.content.split(b"--" + boundary):
        if b'name="' not in part:
            continue
        head, _, value = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        fields[name] = value.rstrip(b"\r\n").decode()
    return fields


PORTRAIT = Generation(image={"type": "portrait", "prompt": "grumpy dwarf", "width": 1024, "height": 1024, "seed": 11},
                      provider="default", campaign_ref="campaign/alpha")


def request(size=1024, seed=11):
    return ImageRequest(type="portrait", prompt="grumpy dwarf", width=size, height=size, seed=seed)


def test_neurons_follow_the_published_price():
    # 104,20 neurons par mégapixel de sortie, un mégapixel au minimum (tarif Workers AI de FLUX.2 klein 4B).
    assert cloudflare_neurons(1024, 1024) == 110
    assert cloudflare_neurons(512, 512) == 105
    assert cloudflare_neurons(1536, 1024) == 164


def test_provider_sends_multipart_and_returns_a_free_png():
    cloudflare = Cloudflare()
    result = run(cloudflare.provider().generate(request()))
    sent = cloudflare.requests[0]
    assert str(sent.url) == (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
                             "/ai/run/@cf/black-forest-labs/flux-2-klein-4b")
    assert sent.headers["authorization"] == "Bearer " + TOKEN
    assert form(sent) == {"prompt": "grumpy dwarf", "width": "1024", "height": "1024", "seed": "11"}
    assert result.provider == "cloudflare" and result.model == "@cf/black-forest-labs/flux-2-klein-4b"
    assert result.cost_amount == 0 and Image.open(io.BytesIO(result.content)).size == (1024, 1024)


@pytest.mark.parametrize("reply,code", [
    (httpx.Response(429, json={"success": False, "errors": [{"code": 4006, "message": "daily free allocation"}]}),
     "daily_quota_exhausted"),
    (httpx.Response(400, json={"success": False, "errors": [{"code": 4006, "message": "daily free allocation"}]}),
     "daily_quota_exhausted"),
    (httpx.Response(429, json={"success": False, "errors": [{"code": 3040, "message": "capacity"}]}), "provider_rate_limited"),
    (httpx.Response(401, text="bad token " + TOKEN), "provider_unauthorized"),
    (httpx.Response(200, json={"success": False, "errors": []}), "invalid_provider_response"),
])
def test_provider_errors_are_coded_and_never_leak_the_token(reply, code):
    with pytest.raises(ProviderError, match=code) as error:
        run(Cloudflare(reply).provider().generate(request()))
    assert TOKEN not in str(error.value)


def test_registry_enables_cloudflare_only_with_both_secrets(monkeypatch):
    for name in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "MEDIA_CLOUDFLARE_DAILY_NEURONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCOUNT)
    assert "cloudflare-image" not in configured_providers()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", TOKEN)
    provider = configured_providers()["cloudflare-image"]
    assert isinstance(provider, CloudflareImageProvider) and provider.daily_neurons == 10000
    monkeypatch.setenv("MEDIA_CLOUDFLARE_DAILY_NEURONS", "9000")
    assert configured_providers()["cloudflare-image"].daily_neurons == 9000
    monkeypatch.setenv("MEDIA_CLOUDFLARE_DAILY_NEURONS", "10001")  # au-delà du gratuit : refusé au démarrage
    with pytest.raises(ProviderError, match="provider_not_configured"):
        configured_providers()


def test_oversized_reply_and_unsupported_size_are_refused():
    huge = httpx.Response(200, content=b"x" * (2 * 1024 + 1))
    with pytest.raises(ProviderError, match="provider_response_too_large"):
        provider = Cloudflare(huge).provider()
        provider.max_bytes = 1024
        run(provider.generate(request()))
    cloudflare = Cloudflare()
    with pytest.raises(ProviderError, match="unsupported_format"):
        run(cloudflare.provider().generate(request(size=2048)))
    assert cloudflare.requests == []


def queue(store, cloudflare, gpu=None, daily=10000):
    providers = {"cloudflare-image": cloudflare.provider(daily_neurons=daily)}
    if gpu is not None:
        providers["local-image"] = gpu.image()
    return JobQueue(store, ProviderRegistry(providers), membership=membership)


def ledger(store):
    with Session(store.engine) as session:
        return {row.day: row.neurons for row in session.exec(select(CloudflareNeurons)).all()}


def seed(value):
    return PORTRAIT.model_copy(update={"image": PORTRAIT.image.model_copy(update={"seed": value})})


def test_default_portrait_goes_to_cloudflare_and_counts_its_neurons(store, monkeypatch):
    monkeypatch.setattr(jobs_module, "utc_day", lambda: "2026-12-29")
    cloudflare, gpu = Cloudflare(), Gpu()
    media = queue(store, cloudflare, gpu)
    job = run(media.submit(PORTRAIT, OWNER))
    assert job.request["provider"] == "cloudflare-image"
    [asset] = done(media, job)
    assert asset.provider == "cloudflare" and asset.cost_amount == 0 and gpu.calls == []
    assert ledger(store) == {"2026-12-29": 110}


def test_spent_quota_falls_back_to_the_local_pc_then_refuses_until_the_next_utc_day(store, monkeypatch):
    day = ["2026-12-29"]
    monkeypatch.setattr(jobs_module, "utc_day", lambda: day[0])
    cloudflare, gpu = Cloudflare(), Gpu()
    media = queue(store, cloudflare, gpu, daily=250)  # deux portraits de 110 neurons, pas trois
    for value in (1, 2):
        done(media, run(media.submit(seed(value), OWNER)))
    assert ledger(store) == {"2026-12-29": 220}
    assert run(media.submit(seed(3), OWNER)).request["provider"] == "local-image"
    gpu.up = False
    with pytest.raises(JobError, match="daily_quota_exhausted"):
        run(media.submit(seed(4), OWNER))
    day[0] = "2026-12-30"  # 00:00 UTC : le quota gratuit repart
    assert run(media.submit(seed(4), OWNER)).request["provider"] == "cloudflare-image"


def test_queued_portraits_count_against_the_quota(store, monkeypatch):
    monkeypatch.setattr(jobs_module, "utc_day", lambda: "2026-12-29")
    media = queue(store, Cloudflare(), Gpu(), daily=250)
    providers = [run(media.submit(seed(value), OWNER)).request["provider"] for value in (1, 2, 3)]
    assert providers == ["cloudflare-image", "cloudflare-image", "local-image"]  # rien n'a encore tourné


def test_quota_spent_between_submission_and_run_fails_without_calling(store, monkeypatch):
    monkeypatch.setattr(jobs_module, "utc_day", lambda: "2026-12-29")
    cloudflare = Cloudflare()
    media = queue(store, cloudflare, daily=250)
    job = run(media.submit(PORTRAIT, OWNER))
    with Session(store.engine) as session:  # un autre usage du compte a pris le quota entre-temps
        session.add(CloudflareNeurons(day="2026-12-29", neurons=200))
        session.commit()
    run(media.run_one())
    assert media.get(job.id.removeprefix("job/"), OWNER).error_code == "daily_quota_exhausted"
    assert cloudflare.requests == [] and ledger(store) == {"2026-12-29": 200}


def test_only_portraits_go_to_cloudflare(store, monkeypatch):
    monkeypatch.setattr(jobs_module, "utc_day", lambda: "2026-12-29")
    media = queue(store, Cloudflare(), Gpu())
    scene = Generation(image={"type": "scene", "prompt": "harbour", "width": 1536, "height": 1024, "seed": 1},
                       provider="default", campaign_ref="campaign/alpha")
    assert run(media.submit(scene, OWNER)).request["provider"] == "local-image"


def test_cloudflare_refusal_marks_the_day_as_spent(store, monkeypatch):
    monkeypatch.setattr(jobs_module, "utc_day", lambda: "2026-12-29")
    refusal = httpx.Response(429, json={"success": False, "errors": [{"code": 4006, "message": "daily free allocation"}]})
    cloudflare, gpu = Cloudflare(refusal), Gpu(up=False)
    media = queue(store, cloudflare, gpu)
    job = run(media.submit(PORTRAIT, OWNER))
    run(media.run_one())
    assert media.get(job.id.removeprefix("job/"), OWNER).error_code == "daily_quota_exhausted"
    assert ledger(store) == {"2026-12-29": 10000}  # le compteur suit Cloudflare : plus aucun appel aujourd'hui
    with pytest.raises(JobError, match="daily_quota_exhausted"):
        run(media.submit(seed(2), OWNER))
    assert len(cloudflare.requests) == 1


def test_without_cloudflare_the_default_is_unchanged(store):
    media = JobQueue(store, ProviderRegistry({"local-image": Gpu(up=False).image()}), membership=membership)
    with pytest.raises(JobError, match="provider_unavailable"):
        run(media.submit(PORTRAIT, OWNER))

