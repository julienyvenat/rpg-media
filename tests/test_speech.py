import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue, Limits
from rpg_media.core.models import Asset, BudgetReservation
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import ProviderError
from rpg_media.providers.speech import FakeSpeechProvider, OpenAISpeechProvider, SpeechRequest, VoiceCatalog, split_text, validate_audio


def run(coro):
    return asyncio.run(coro)


def identity():
    return {"sub":"user/alice","token_use":"user","campaigns":{"campaign/alpha":"gm"},"scope":["media:read","media:generate"]}


async def membership(principal,campaign):
    return principal["campaigns"].get(campaign)


@pytest.fixture
def queue(tmp_path):
    store=AssetStore(Settings(tmp_path,"sqlite:///"+str(tmp_path/"media.sqlite")))
    value=JobQueue(store,{"fake":FakeSpeechProvider()},membership=membership)
    yield value
    store.close()


def generation(text="Bonjour aventurier.",**kwargs):
    return Generation(speech={"text":text,"lang":"fr","voice_id":"alloy","format":"wav",**kwargs},provider="fake",campaign_ref="campaign/alpha")


def test_segmentation_preserves_unicode_whitespace_and_sentence_boundaries():
    for text in ("Bonjour. "*1000,"Longue phrase avec espaces "*500,"é"*9000,"Bonjour…\n\n«Salut !» Encore une phrase. "*500):
        parts=split_text(text)
        assert "".join(parts)==text and all(0<len(part)<=4096 for part in parts)
    assert split_text("Bonjour. Salut ! Encore.",limit=17)==["Bonjour. Salut ! ","Encore."]


def test_fake_fr_en_deterministic_and_browser_wav():
    provider=FakeSpeechProvider()
    first=run(provider.generate(SpeechRequest(text="Bonjour !",lang="fr",format="wav")))
    assert first==run(provider.generate(SpeechRequest(text="Bonjour !",lang="fr",format="wav")))
    assert first.content!=run(provider.generate(SpeechRequest(text="Hello!",lang="en",format="wav"))).content
    assert validate_audio(first.content,first.mime)>0 and first.cost_amount==0


def test_audio_job_segments_cache_provenance_and_voice_campaign_isolation(queue):
    queue.voices=VoiceCatalog({("campaign/alpha","codex:npc/dragon"):"echo"})
    provenance={"license":None,"attribution":{"en":None,"fr":None}}
    request=Generation(speech={"text":"Bonjour. "*1000,"lang":"fr","character_ref":"codex:npc/dragon","format":"wav"},
                       provider="fake",campaign_ref="campaign/alpha",provenance=provenance)
    first=run(queue.submit(request,identity()))
    assert first.request["speech"]["voice_id"]=="echo"
    assert len(first.request["segments"])>1
    run(queue.run_one())
    complete=queue.get(first.id.removeprefix("job/"),identity())
    assert complete.status=="done" and len(complete.asset_ids)==len(first.request["segments"])
    assert run(queue.submit(request,identity())).id==first.id
    for index,ident in enumerate(complete.asset_ids):
        asset=queue.store.get(ident.removeprefix("asset/"),identity())
        params=asset.generation_parameters
        assert asset.type=="voice" and asset.mime=="audio/wav" and asset.provenance==provenance
        assert params["index"]==index and params["segment_count"]==len(complete.asset_ids) and params["duration_seconds"]>0
        assert params["request"]["voice_id"]=="echo"
    with pytest.raises(ProviderError,match="voice_not_found"):
        queue.voices.apply(SpeechRequest(text="Bonjour",character_ref="codex:npc/dragon"),"campaign/beta")


def test_all_segments_reserved_before_any_call(queue):
    calls=[]
    class Paid(FakeSpeechProvider):
        max_characters=10
        def cost_upper_bound(self,request):
            return Decimal("0.4")
        async def generate(self,request):
            calls.append(request.text)
            return replace(await super().generate(request),cost_amount=Decimal("0.3"))
    queue.providers={"fake":Paid()}
    queue.limits=Limits(global_eur=Decimal("1"),usd_to_eur=Decimal("1"))
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.submit(generation("a"*30),identity()))
    assert calls==[]
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"))
    job=run(queue.submit(generation("a"*30),identity()))
    with Session(queue.store.engine) as session:
        assert session.get(BudgetReservation,job.id).estimated_eur_micros==1200000
    run(queue.run_one())
    assert len(calls)==3
    with Session(queue.store.engine) as session:
        reservation=session.get(BudgetReservation,job.id)
        assert reservation.actual_eur_micros==900000 and reservation.status=="settled"


def test_segment_overrun_stops_before_next_billable_call(queue):
    calls=[]
    class Overruns(FakeSpeechProvider):
        max_characters=10
        def cost_upper_bound(self,request):
            return Decimal("0.4")
        async def generate(self,request):
            calls.append(request.text)
            return replace(await super().generate(request),cost_amount=Decimal("0.7"))
    queue.providers={"fake":Overruns()}
    queue.limits=Limits(global_eur=Decimal("0.8"),usd_to_eur=Decimal("1"))
    job=run(queue.submit(generation("a"*20),identity()))
    run(queue.run_one())
    failed=queue.get(job.id.removeprefix("job/"),identity())
    assert failed.status=="failed" and failed.error_code=="provider_contract_violation"
    assert len(calls)==1 and failed.asset_ids==[]
    with Session(queue.store.engine) as session:
        assert session.exec(select(Asset)).all()==[]
        reservation=session.get(BudgetReservation,job.id)
        assert reservation.status=="settled" and reservation.actual_eur_micros==700000


def test_partial_failure_does_not_publish_segments_and_keeps_reservation(queue):
    class Broken(FakeSpeechProvider):
        max_characters=10
        count=0
        def cost_upper_bound(self,request):
            return Decimal("0.4")
        async def generate(self,request):
            self.count+=1
            if self.count==2:
                raise ProviderError("provider_unavailable")
            return replace(await super().generate(request),cost_amount=Decimal("0.3"))
    queue.providers={"fake":Broken()}
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"))
    job=run(queue.submit(generation("a"*30),identity()))
    run(queue.run_one())
    failed=queue.get(job.id.removeprefix("job/"),identity())
    assert failed.status=="failed" and failed.asset_ids==[]
    with Session(queue.store.engine) as session:
        assert session.exec(select(Asset)).all()==[]
        reservation=session.get(BudgetReservation,job.id)
        assert reservation.status=="reserved" and reservation.estimated_eur_micros==1200000


def test_openai_binary_request_mock_only_and_unknown_cost(queue):
    content=Path(__file__).with_name("fixtures").joinpath("silence.mp3").read_bytes()
    sent=[]
    def handler(request):
        sent.append(request)
        return httpx.Response(200,headers={"content-type":"audio/mpeg"},content=content)
    provider=OpenAISpeechProvider(api_key="SUPER_SECRET",transport=httpx.MockTransport(handler))
    result=run(provider.generate(SpeechRequest(text="Bonjour",lang="fr")))
    assert result.content==content and result.cost_amount is None and result.mime=="audio/mpeg"
    body=json.loads(sent[0].content)
    assert body=={"model":"tts-1","input":"Bonjour","voice":"alloy","response_format":"mp3","speed":1.0}
    assert "SUPER_SECRET" not in str(sent[0].url)
    queue.providers={"fake":provider}
    with pytest.raises(JobError,match="model_not_approved"):
        run(queue.submit(generation(),identity()))
    assert len(sent)==1


@pytest.mark.parametrize("status,content,mime",[(401,b"SUPER_SECRET","text/plain"),(429,b"SUPER_SECRET","text/plain"),
    (200,b"ID3not valid audio","audio/mpeg"),(200,b"<html>private</html>","text/html")])
def test_provider_error_and_corrupt_audio_never_expose_input(status,content,mime):
    provider=OpenAISpeechProvider(api_key="SUPER_SECRET",transport=httpx.MockTransport(lambda req:httpx.Response(status,headers={"content-type":mime},content=content)))
    with pytest.raises(ProviderError) as exc:
        run(provider.generate(SpeechRequest(text="PRIVATE_DIALOGUE")))
    assert "SUPER_SECRET" not in str(exc.value) and "PRIVATE_DIALOGUE" not in str(exc.value)


def test_wave_truncation_refused():
    result=run(FakeSpeechProvider().generate(SpeechRequest(text="Bonjour",format="wav")))
    with pytest.raises(ProviderError,match="invalid_audio"):
        validate_audio(result.content[:-50],"audio/wav")


def test_storage_batch_failure_publishes_no_partial_metadata(queue):
    result=run(FakeSpeechProvider().generate(SpeechRequest(text="Bonjour",format="wav")))
    metadata={"type":"voice","mime":"audio/wav","request_fingerprint":"batch","provider":"fake-speech","owner_sub":"user/alice"}
    with pytest.raises(ValueError):
        queue.store.create_many([(result.content,metadata),(b"not audio",metadata)])
    with Session(queue.store.engine) as session:
        assert session.exec(select(Asset)).all()==[]


def test_legacy_asset_additive_migration_preserves_metadata(tmp_path):
    from sqlalchemy import Column, MetaData, Table
    from sqlmodel import create_engine
    settings=Settings(tmp_path,"sqlite:///"+str(tmp_path/"media.sqlite"))
    engine=create_engine(settings.database_url)
    legacy=Table("asset",MetaData(),*[Column(column.name,column.type,primary_key=column.primary_key,nullable=column.nullable)
        for column in Asset.__table__.columns if column.name!="generation_parameters"])
    legacy.create(engine)
    asset=Asset(type="portrait",mime="image/png",size_bytes=4,content_sha256="f"*64,request_fingerprint="legacy",provider="fake",owner_sub="user/alice")
    fields=asset.model_dump()
    fields.pop("generation_parameters")
    with engine.begin() as connection:
        connection.execute(legacy.insert().values(**fields))
    engine.dispose()
    for _ in range(2):
        store=AssetStore(settings)
        try:
            preserved=store.get(asset.id.removeprefix("asset/"),identity())
            assert preserved.generation_parameters=={} and preserved.request_fingerprint=="legacy"
        finally:
            store.close()
