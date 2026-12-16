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


def test_failed_job_is_regenerated_in_background_for_its_owner(queue):
    """ME-12 : une image en échec est regénérée en arrière-plan, avec la même demande, pour le même propriétaire."""
    calls=[]
    class Flaky(FakeImageProvider):
        async def generate(self, request):
            calls.append(request.prompt)
            if len(calls)==1:
                raise ProviderError("provider_unavailable")
            return await super().generate(request)
    queue.providers={"fake":Flaky()}
    owner=principal("service/gm-agents",service=True)
    first=run(queue.submit(generation(),owner))
    run(queue.run_one())
    ident=first.id.removeprefix("job/")
    assert queue.get(ident,owner).status=="failed"
    table=principal("service/table",service=True)
    with pytest.raises(JobError,match="not_found"):
        run(queue.regenerate(ident,table,campaign_ref="campaign/beta"))
    again=run(queue.regenerate(ident,table,campaign_ref="campaign/alpha"))
    assert again.id!=first.id and again.status=="queued" and again.owner_sub=="service/gm-agents"
    assert again.request_fingerprint==first.request_fingerprint
    # Notification : le job en échec désigne sa regénération, et une seconde demande ne la double pas.
    assert queue.get(ident,owner).request["regenerated_by"]==again.id
    assert run(queue.regenerate(ident,table)).id==again.id
    run(queue.run_one())
    done=queue.get(again.id.removeprefix("job/"),table)
    assert done.status=="done" and len(done.asset_ids)==1 and calls==["Dragon","Dragon"]
    # Rien à regénérer pour un job abouti : il est rendu tel quel.
    assert run(queue.regenerate(again.id.removeprefix("job/"),table)).id==again.id


def test_regeneration_keeps_authority_quotas_and_budget(queue):
    class Broken(BoundedProvider):
        async def generate(self, request):
            raise ProviderError("provider_unavailable")
    queue.providers={"fake":Broken()}
    queue.limits=Limits(global_eur=Decimal("1"),usd_to_eur=Decimal("1"))
    first=run(queue.submit(generation(),principal()))
    run(queue.run_one())
    ident=first.id.removeprefix("job/")
    # Lecture seule, joueur, autre campagne : refusés ou introuvables.
    reader={**principal(),"scope":["media:read"]}
    with pytest.raises(JobError,match="forbidden"):
        run(queue.regenerate(ident,reader))
    for stranger in (principal("user/bob",role="player"),principal("user/bob",campaign="campaign/beta")):
        with pytest.raises(JobError,match="not_found"):
            run(queue.regenerate(ident,stranger))
    # La réservation ambiguë du premier essai reste comptée : pas de second appel sans budget.
    with pytest.raises(JobError,match="budget_exceeded"):
        run(queue.regenerate(ident,principal("user/gm")))
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"),campaign_per_day=1)
    with pytest.raises(JobError,match="campaign_quota_exceeded"):
        run(queue.regenerate(ident,principal("user/gm")))
    queue.limits=Limits(global_eur=Decimal("2"),usd_to_eur=Decimal("1"))
    # Le propriétaire n'est plus MJ de la campagne : rien n'est relancé en son nom.
    async def demoted(identity, campaign):
        return "player" if identity["sub"]=="user/alice" else await membership(identity, campaign)
    queue.membership=demoted
    with pytest.raises(JobError,match="forbidden"):
        run(queue.regenerate(ident,principal("user/gm")))
    queue.membership=membership
    again=run(queue.regenerate(ident,principal("user/gm")))
    with Session(queue.store.engine) as session:
        assert session.get(BudgetReservation,again.id).estimated_eur_micros==600000


def test_regeneration_refuses_uncampaigned_and_personal_jobs(queue):
    class Broken(FakeImageProvider):
        async def generate(self, request):
            raise ProviderError("provider_unavailable")
    queue.providers={"fake":Broken()}
    mine=run(queue.submit(generation(campaign=None),principal(campaign=None)))
    run(queue.run_one())
    with pytest.raises(JobError,match="unsupported_operation"):
        run(queue.regenerate(mine.id.removeprefix("job/"),principal(campaign=None)))


# CDC Accès rapide aux tables, lot 5 (ART-15) : génération anticipée prioritaire, annulation de l'improbable.

def preparer(sub="service/gm-agents"):
    return {"sub":sub,"token_use":"service","scope":["media:read","media:generate","media:prepare"],"campaigns":{}}


def prepared(prompt, **kwargs):
    return Generation(image={"type":"portrait","prompt":prompt,"width":64,"height":64},provider="fake",
                      universe_ref="codex:universe/coast",**kwargs)


def test_anticipated_jobs_are_claimed_before_older_ordinary_jobs(queue):
    ordinary = run(queue.submit(generation("Old tavern"), principal()))
    anticipated = run(queue.submit(prepared("Ambush", priority="anticipated"), preparer()))
    later = run(queue.submit(prepared("Lighthouse"), preparer()))
    assert anticipated.priority == 1 and ordinary.priority == 0 and later.priority == 0
    assert [queue.claim().id for _ in range(3)] == [anticipated.id, ordinary.id, later.id]


def test_only_the_preparation_authority_asks_for_the_anticipated_priority(queue):
    for who in (principal(), principal(role="player"), principal(sub="service/table", service=True)):
        with pytest.raises(JobError) as error:
            run(queue.submit(generation("Jump the queue", priority="anticipated"), who))
        assert error.value.code == "forbidden"


def test_priority_stays_outside_the_fingerprint_and_only_rises(queue):
    ordinary = run(queue.submit(prepared("Crypt"), preparer()))
    raised = run(queue.submit(prepared("Crypt", priority="anticipated"), preparer()))
    assert raised.id == ordinary.id and raised.priority == 1
    again = run(queue.submit(prepared("Crypt"), preparer()))
    assert again.id == ordinary.id and again.priority == 1  # une demande ordinaire ne la fait jamais redescendre


def test_owner_cancels_a_queued_anticipated_job_and_its_reservation_is_released(queue):
    job = run(queue.submit(prepared("Ambush", priority="anticipated"), preparer()))
    assert run(queue.cancel(job.id.removeprefix("job/"), preparer("service/codex"))) is None  # autre demandeur
    assert run(queue.cancel(job.id.removeprefix("job/"), principal())) is None  # MJ d'une campagne : introuvable
    cancelled = run(queue.cancel(job.id.removeprefix("job/"), preparer()))
    assert cancelled.status == "failed" and cancelled.error_code == "cancelled"
    with Session(queue.store.engine) as session:
        reservation = session.get(BudgetReservation, job.id)
        assert reservation.status == "settled" and reservation.actual_eur_micros == 0
    assert run(queue.run_one()) is False  # rien n'est parti chez le fournisseur
    fresh = run(queue.submit(prepared("Ambush", priority="anticipated"), preparer()))
    assert fresh.id != job.id and fresh.status == "queued"  # redevenu probable : une nouvelle demande repart


def test_cancelled_jobs_do_not_count_in_the_daily_quota(queue):
    queue.limits = replace(queue.limits, prepare_per_day=2)
    first = run(queue.submit(prepared("One", priority="anticipated"), preparer()))
    run(queue.cancel(first.id.removeprefix("job/"), preparer()))
    run(queue.submit(prepared("Two", priority="anticipated"), preparer()))
    run(queue.submit(prepared("Three", priority="anticipated"), preparer()))
    with pytest.raises(JobError) as error:
        run(queue.submit(prepared("Four", priority="anticipated"), preparer()))
    assert error.value.code == "user_quota_exceeded"


def test_only_queued_anticipated_jobs_can_be_cancelled(queue):
    ordinary = run(queue.submit(prepared("Crypt"), preparer()))
    with pytest.raises(JobError) as error:
        run(queue.cancel(ordinary.id.removeprefix("job/"), preparer()))
    assert error.value.code == "not_cancellable"
    anticipated = run(queue.submit(prepared("Ambush", priority="anticipated"), preparer()))
    assert run(queue.run_one()) and run(queue.run_one())
    done = run(queue.cancel(anticipated.id.removeprefix("job/"), preparer()))
    assert done.status == "done" and done.asset_ids  # déjà fait : gardé tel quel (ART-18)
