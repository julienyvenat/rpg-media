import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import time

import pytest
from sqlmodel import Session, select

from rpg_media.config import Settings
from rpg_media.core.jobs import Generation, JobError, JobQueue, Limits
from rpg_media.core.models import BudgetReservation, Job
from rpg_media.core.storage import AssetStore
from rpg_media.providers.images import FakeImageProvider, ProviderError


def principal(sub="user/alice", campaign="campaign/alpha", role="gm", service=False):
    return {"sub":sub,"token_use":"service" if service else "user", "scope":["media:read","media:generate"],
            "campaigns":{campaign:role} if campaign else {}}


async def membership(identity, campaign):
    return identity["campaigns"].get(campaign) if campaign else "active"


def generation(prompt="Dragon",campaign="campaign/alpha",**kwargs):
    return Generation(image={"type":"portrait","prompt":prompt,"width":64,"height":64},
                      provider="fake",campaign_ref=campaign,**kwargs)


@pytest.fixture
def queue(tmp_path):
    store=AssetStore(Settings(tmp_path,"sqlite:///"+str(tmp_path/"media.sqlite")))
    result=JobQueue(store,{"fake":FakeImageProvider()},membership=membership)
    yield result
    store.close()


def run(coro):
    return asyncio.run(coro)


def test_durable_job_cache_provenance_and_owner_campaign_isolation(queue):
    provenance={"source_ref":"rules:spell/dragon","edition_id":"srd-2024","license":"CC-BY-4.0",
                "attribution":{"en":"Original author","fr":"Auteur original"}}
    req=generation(provenance=provenance)
    first=run(queue.submit(req,principal()))
    assert first.status=="queued"
    assert run(queue.submit(req,principal())).id==first.id
    assert run(queue.run_one())
    complete=queue.get(first.id.removeprefix("job/"),principal())
    assert complete.status=="done" and len(complete.asset_ids)==1
    cached=run(queue.submit(req,principal()))
    assert cached.id==first.id
    asset=queue.store.get(complete.asset_ids[0].removeprefix("asset/"),principal())
    assert asset.provenance==provenance
    assert asset.prompt=="Dragon" and asset.cost_amount==0
    reopened=JobQueue(queue.store,queue.providers,membership=membership)
    assert reopened.get(first.id.removeprefix("job/"),principal()).asset_ids==complete.asset_ids
    assert run(reopened.submit(req,principal())).id==first.id
    other=run(queue.submit(req,principal("user/bob")))
    another_campaign=run(queue.submit(generation(campaign="campaign/beta",provenance=provenance),principal(campaign="campaign/beta")))
    changed_source=run(queue.submit(generation(provenance={**provenance,"edition_id":"srd-2014"}),principal()))
    assert len({first.id,other.id,another_campaign.id,changed_source.id})==4
    assert queue.get(first.id.removeprefix("job/"),principal("user/bob",role="player")) is None
    assert queue.get(first.id.removeprefix("job/"),principal("user/alice",campaign=None)) is None
    assert queue.get(first.id.removeprefix("job/"),principal("user/bob")) is not None


def test_unknown_provenance_values_are_preserved_and_cached(queue):
    provenance={"source_ref":None,"edition_id":None,"license":None,
                "attribution":{"en":None,"fr":None}}
    req=generation(provenance=provenance)
    first=run(queue.submit(req,principal()))
    run(queue.run_one())
    cached=run(queue.submit(req,principal()))
    asset=queue.store.get(cached.asset_ids[0].removeprefix("asset/"),principal())
    assert first.id==cached.id and asset.provenance==provenance


def test_generation_membership_checks_cache_and_worker(queue):
    first=run(queue.submit(generation(),principal()))
    run(queue.run_one())
    async def excluded(*args):
        return None
    queue.membership=excluded
    with pytest.raises(JobError,match="forbidden"):
        run(queue.submit(generation(),principal()))
    async def down(*args):
        raise OSError("PRIVATE hub response")
    queue.membership=down
    with pytest.raises(JobError,match="hub_unavailable") as exc:
        run(queue.submit(generation(),principal()))
    assert "PRIVATE" not in repr(exc.value)
    queue.membership=membership
    pending=run(queue.submit(generation("Second"),principal()))
    queue.membership=excluded
    assert run(queue.run_one())
    failed=queue.get(pending.id.removeprefix("job/"),principal())
    assert failed.status=="failed" and failed.error_code=="forbidden"
    with Session(queue.store.engine) as session:
        assert session.get(BudgetReservation,pending.id).status=="settled"
    assert queue.get(first.id.removeprefix("job/"),principal()).status=="done"


def test_default_hub_fail_closed_and_scope_service_checks(queue):
    secured=JobQueue(queue.store,queue.providers)
    with pytest.raises(JobError,match="hub_unavailable"):
        run(secured.submit(generation(),principal()))
    for identity in ({**principal(),"scope":["media:read"]}, principal("service/rpg-table",role="player",service=True)):
        with pytest.raises(JobError,match="forbidden"):
            run(queue.submit(generation(),identity))
    with pytest.raises(JobError,match="forbidden"):
        run(queue.submit(generation(campaign=None),principal("service/rpg-table",campaign=None,service=True)))


def test_concurrent_dedup_and_atomic_quotas(queue):
    queue.limits=Limits(user_per_day=1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs=list(pool.map(lambda _:run(queue.submit(generation(),principal())),range(8)))
    assert len({job.id for job in jobs})==1
    with pytest.raises(JobError,match="user_quota_exceeded"):
        run(queue.submit(generation("Another"),principal()))
    queue.limits=Limits(user_per_day=100,campaign_per_day=1)
    with pytest.raises(JobError,match="campaign_quota_exceeded"):
        run(queue.submit(generation(),principal("user/bob")))
    assert run(queue.submit(generation(),principal())).id==jobs[0].id


class BoundedProvider(FakeImageProvider):
    def cost_upper_bound(self, request):
        return Decimal("0.6")
    async def generate(self, request):
        return replace(await super().generate(request),cost_amount=Decimal("0.5"))


def test_atomic_global_budget_and_currency_conversion(queue):
    queue.providers={"fake":BoundedProvider()}
    queue.limits=Limits(global_eur=Decimal("1"),usd_to_eur=Decimal("1"))
    def submit(prompt):
        try:
            return run(queue.submit(generation(prompt),principal())).id
        except JobError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(submit,["First","Second"]))
    assert results.count("budget_exceeded")==1
    assert run(queue.run_one())
    with Session(queue.store.engine) as session:
        reservation=session.exec(select(BudgetReservation)).one()
        assert reservation.status=="settled" and reservation.actual_eur_micros==500000
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.submit(generation("Third"),principal()))
    queue.limits=Limits(global_eur=Decimal("10"))
    with pytest.raises(JobError,match="conversion_unknown"):
        run(queue.submit(generation("Fourth"),principal()))
    queue.limits=Limits(usd_to_eur=Decimal("1"))
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.submit(generation("Fifth"),principal()))


def test_unknown_estimate_is_not_permission_to_bill(queue):
    class Estimated(FakeImageProvider):
        estimated_cost=Decimal("0.1")
        def cost_upper_bound(self, request):
            return None
    queue.providers={"fake":Estimated()}
    queue.limits=Limits(global_eur=Decimal("100"),usd_to_eur=Decimal("1"))
    with pytest.raises(JobError,match="cost_unknown"):
        run(queue.submit(generation(),principal()))
    with Session(queue.store.engine) as session:
        assert not session.exec(select(Job)).all()


def test_failed_call_keeps_reservation_and_retry_is_explicit(queue):
    class Broken(BoundedProvider):
        async def generate(self, request):
            raise ProviderError("provider_unavailable")
    queue.providers={"fake":Broken()}
    queue.limits=Limits(global_eur=Decimal("1"),usd_to_eur=Decimal("1"))
    first=run(queue.submit(generation(),principal()))
    run(queue.run_one())
    assert queue.get(first.id.removeprefix("job/"),principal()).status=="failed"
    with Session(queue.store.engine) as session:
        assert session.get(BudgetReservation,first.id).status=="reserved"
    assert run(queue.run_one()) is False
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.submit(generation(),principal()))
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"))
    retry=run(queue.submit(generation(),principal()))
    assert retry.id!=first.id


def test_known_cost_overrun_is_accounted_even_when_asset_rejected(queue):
    calls=[]
    class Overspent(BoundedProvider):
        async def generate(self, request):
            calls.append(request.prompt)
            return replace(await super().generate(request),cost_amount=Decimal("1.5"))
    queue.providers={"fake":Overspent()}
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"))
    first=run(queue.submit(generation(),principal()))
    second=run(queue.submit(generation("Already queued"),principal()))
    run(queue.run_one())
    failed=queue.get(first.id.removeprefix("job/"),principal())
    assert failed.status=="failed" and failed.error_code=="provider_contract_violation" and not failed.asset_ids
    with Session(queue.store.engine) as session:
        reservation=session.get(BudgetReservation,first.id)
        assert reservation.status=="settled" and reservation.actual_eur_micros==1500000
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.submit(generation("Second"),principal()))
    run(queue.run_one())
    assert queue.get(second.id.removeprefix("job/"),principal()).error_code=="budget_exceeded"
    assert calls==["Dragon"]


def test_restart_running_job_fails_without_provider_replay(queue):
    first=run(queue.submit(generation(),principal()))
    queue.claim()
    async def scenario():
        await queue.start()
        try:
            job=await queue.wait(first.id.removeprefix("job/"),principal(),0)
            assert job.status=="failed" and job.error_code=="worker_interrupted"
        finally:
            await queue.stop()
    run(scenario())
    with Session(queue.store.engine) as session:
        assert session.get(BudgetReservation,first.id).status=="reserved"


def test_nonblocking_wait_and_single_worker_lock(queue):
    async def scenario():
        first=await queue.submit(generation(),principal())
        await queue.start()
        another=JobQueue(queue.store,queue.providers,membership=membership)
        try:
            with pytest.raises(JobError,match="worker_already_running"):
                await another.start()
            job=await queue.wait(first.id.removeprefix("job/"),principal(),1)
            assert job.status=="done"
            for seconds in (-1,31,True,0.1):
                with pytest.raises(JobError,match="invalid_wait"):
                    await queue.wait(first.id.removeprefix("job/"),principal(),seconds)
        finally:
            await queue.stop()
    run(scenario())
