from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import fcntl
import hashlib
import json
import os
from typing import Awaitable, Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, text
from sqlmodel import Session, SQLModel, select

from rpg_media.providers.images import FakeImageProvider, ImageProvider, ImageRequest, OpenRouterImageProvider, ProviderError
from rpg_media.providers.registry import image_provider_key
from rpg_media.providers.speech import SpeechProvider, SpeechRequest, VoiceCatalog, split_text, validate_audio
from .models import BudgetReservation, CampaignMediaPolicy, Job
from .storage import AssetStore
from .styles import StyleCatalog


class JobError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Generation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: ImageRequest | None = None
    speech: SpeechRequest | None = None
    provider: str = Field(min_length=1, max_length=100)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    campaign_ref: str | None = Field(default=None, pattern=r"^campaign/[a-zA-Z0-9_-]+$", max_length=200)
    universe_ref: str | None = Field(default=None, max_length=300)
    style_id: str | None = Field(default=None, max_length=200)
    provenance: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def bounded_provenance(self):
        if (self.image is None)==(self.speech is None):
            raise ValueError("Exactly one generation kind required")
        if self.speech is not None and self.style_id is not None:
            raise ValueError("Image style cannot apply to speech")
        encoded = json.dumps(self.provenance, allow_nan=False)
        if len(encoded.encode()) > 16384:
            raise ValueError("Provenance too large")
        allowed = {"source_ref", "edition_id", "license", "attribution", "modification_notice"}
        if set(self.provenance) - allowed:
            raise ValueError("Invalid provenance")
        for key in ("source_ref", "edition_id", "license"):
            if key in self.provenance and self.provenance[key] is not None and not isinstance(self.provenance[key], str):
                raise ValueError("Invalid provenance")
        for key in ("attribution", "modification_notice"):
            if key in self.provenance:
                value = self.provenance[key]
                if not isinstance(value, dict) or set(value) != {"en", "fr"} or any(v is not None and not isinstance(v,str) for v in value.values()):
                    raise ValueError("Invalid attribution")
        if (self.provenance.get("source_ref") or "").startswith("rules:") and not self.provenance.get("edition_id"):
            raise ValueError("Rules provenance requires edition")
        if self.speech is not None and self.model is not None:
            raise ValueError("Image model override only")
        return self


class CampaignPolicyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_model: str | None = Field(default=None, min_length=1, max_length=200)
    responsible_sub: str | None = Field(default=None, pattern=r"^user/[a-zA-Z0-9_-]+$", max_length=200)


@dataclass(frozen=True)
class Limits:
    global_eur: Decimal = Decimal("0")
    user_per_day: int = 100
    campaign_per_day: int = 500
    # Explicit deployment configuration; never guessed from online exchange rates.
    usd_to_eur: Decimal | None = None

    @classmethod
    def from_env(cls):
        rate = os.environ.get("MEDIA_USD_TO_EUR")
        return cls(Decimal(os.environ.get("MEDIA_BUDGET_EUR", "0")),
                   int(os.environ.get("MEDIA_USER_DAILY_QUOTA", "100")),
                   int(os.environ.get("MEDIA_CAMPAIGN_DAILY_QUOTA", "500")),
                   Decimal(rate) if rate else None)

    def __post_init__(self):
        if (not self.global_eur.is_finite() or self.global_eur < 0 or self.global_eur > Decimal("1000000000")
                or self.user_per_day < 1 or self.campaign_per_day < 1
                or (self.usd_to_eur is not None and (not self.usd_to_eur.is_finite() or self.usd_to_eur <= 0))):
            raise ValueError("Invalid budget limits")

    def euros(self, amount: Decimal | None, currency: str) -> int:
        if amount is None or not amount.is_finite() or amount < 0:
            raise JobError("cost_unknown")
        if currency not in ("EUR", "USD"):
            raise JobError("currency_unknown")
        if currency == "USD" and amount:
            if self.usd_to_eur is None:
                raise JobError("conversion_unknown")
            amount *= self.usd_to_eur
        if amount > Decimal("1000000000"):
            raise JobError("budget_exceeded")
        return int((amount*1_000_000).to_integral_value(rounding=ROUND_CEILING))


# Return the current campaign role, or 'active' for an unscoped human account.
Membership = Callable[[dict, str | None], Awaitable[str | None]]


async def unavailable_membership(principal, campaign):
    raise JobError("hub_unavailable")


class JobQueue:
    def __init__(self, store: AssetStore, providers: dict[str, ImageProvider | SpeechProvider], *,
                 membership: Membership = unavailable_membership, limits: Limits = Limits(), styles=None, voices=None):
        self.store, self.providers, self.membership, self.limits = store, providers, membership, limits
        self.styles = styles or StyleCatalog()
        self.voices = voices or VoiceCatalog()
        self.task = None
        self.lock_file = None
        SQLModel.metadata.create_all(store.engine)
        with store.engine.begin() as connection:
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS active_job_fingerprint ON job(request_fingerprint) WHERE status != 'failed'"))

    async def authorize(self, principal, campaign, *, submitting=False):
        if submitting and "media:generate" not in principal.get("scope", []):
            raise JobError("forbidden")
        expected = principal.get("campaigns", {}).get(campaign) if campaign else "active"
        if (campaign and expected not in ("gm", "player")) or (principal.get("token_use") == "service" and (not campaign or expected != "gm")):
            raise JobError("forbidden")
        try:
            current = await self.membership(principal, campaign)
        except JobError:
            raise
        except Exception:
            raise JobError("hub_unavailable") from None
        if current != expected:
            raise JobError("forbidden")
        return current

    def image_policy(self, campaign):
        with Session(self.store.engine) as session:
            return session.get(CampaignMediaPolicy, campaign) if campaign else None

    def policy_view(self, campaign):
        policy = self.image_policy(campaign)
        default = getattr(self.providers, "default_image_model", None)
        return {"campaign_ref": campaign, "responsible_sub": policy.responsible_sub if policy else None,
                "image_model": policy.image_model if policy else None,
                "effective_image_model": (policy.image_model if policy else None) or default,
                "approved_image_models": list(getattr(self.providers, "image_models", ())),
                "best_effort": True}

    async def get_policy(self, campaign, principal):
        if "media:read" not in principal.get("scope", []):
            raise JobError("forbidden")
        await self.authorize(principal, campaign)
        return self.policy_view(campaign)

    async def approved_image_provider(self, model, *, verify_free=False):
        if model not in getattr(self.providers, "image_models", ()):
            raise JobError("model_not_approved")
        provider = self.providers.get(image_provider_key(model))
        if not isinstance(provider, OpenRouterImageProvider) or provider.model != model:
            raise JobError("provider_unavailable")
        if verify_free:
            await provider.validate_free_model()
        return provider

    async def patch_policy(self, campaign, patch, principal):
        if principal.get("token_use") != "user":
            raise JobError("forbidden")
        role = await self.authorize(principal, campaign, submitting=True)
        policy = self.image_policy(campaign)
        if role != "gm" and (not policy or policy.responsible_sub != principal["sub"]):
            raise JobError("forbidden")
        target = None
        if "responsible_sub" in patch.model_fields_set:
            if role != "gm":
                raise JobError("forbidden")
            if patch.responsible_sub is not None:
                target = {"sub": patch.responsible_sub, "token_use": "user", "campaigns": {campaign: "player"}}
                await self.authorize(target, campaign)
        if "image_model" in patch.model_fields_set and patch.image_model is not None:
            await self.approved_image_provider(patch.image_model, verify_free=True)
        # Catalogue I/O can outlive current membership. Refresh both identities,
        # with the actor last, before the short transaction without await points.
        if target is not None:
            await self.authorize(target, campaign)
        role = await self.authorize(principal, campaign, submitting=True)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            policy = session.get(CampaignMediaPolicy, campaign) or CampaignMediaPolicy(campaign_ref=campaign)
            # Recheck persisted delegation under the write lock.
            if role != "gm" and policy.responsible_sub != principal["sub"]:
                raise JobError("forbidden")
            for key in patch.model_fields_set:
                setattr(policy, key, getattr(patch, key))
            session.add(policy)
            session.commit()
        return self.policy_view(campaign)

    async def resolve_generation(self, generation):
        if generation.image is None:
            return generation
        provider = self.providers.get(generation.provider)
        if isinstance(provider, FakeImageProvider) and generation.model is None:
            return generation
        if generation.provider != "openrouter-image":
            raise JobError("provider_unavailable" if provider is None else "model_not_approved")
        policy = self.image_policy(generation.campaign_ref)
        model = generation.model or (policy.image_model if policy else None) or getattr(self.providers, "default_image_model", None)
        if model is None:
            raise JobError("provider_unavailable")
        await self.approved_image_provider(model)
        return generation.model_copy(update={"provider": image_provider_key(model), "model": model})

    def prepared(self, generation: Generation, principal):
        provider = self.providers.get(generation.provider)
        if provider is None:
            raise JobError("provider_unavailable")
        if generation.image is not None:
            if not isinstance(provider,ImageProvider):
                raise JobError("unsupported_operation")
            image, style = self.styles.apply(generation.image, generation.style_id, generation.universe_ref)
            image = ImageRequest.model_validate(image.model_dump())
            requests=[image]
            content={"image":image.model_dump(mode="json"),"input_prompt":generation.image.prompt}
            kind="image"
        else:
            if not isinstance(provider,SpeechProvider):
                raise JobError("unsupported_operation")
            speech=SpeechRequest.model_validate(self.voices.apply(generation.speech,generation.campaign_ref).model_dump())
            requests=[speech.model_copy(update={"text":segment}) for segment in split_text(speech.text,provider.max_characters)]
            content={"speech":speech.model_dump(mode="json"),"input_text":generation.speech.text,
                     "segments":[request.model_dump(mode="json") for request in requests]}
            style=None
            kind="speech"
        for request in requests:
            provider.validate_format(request)
        payload = {
            "schema": 2, "kind":kind, **content,
            "universe_ref": generation.universe_ref, "campaign_ref": generation.campaign_ref,
            "style": {"id":style.id,"version":style.version} if style else None,
            "provider": generation.provider, "provider_name": provider.name, "model": provider.model,
            "provider_version": provider.config_version, "provenance": generation.provenance,
            "owner_sub": principal["sub"],
        }
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",",":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        return provider, requests, payload, fingerprint

    async def submit(self, generation: Generation, principal: dict) -> Job:
        await self.authorize(principal, generation.campaign_ref, submitting=True)
        generation = await self.resolve_generation(generation)
        provider, requests, payload, fingerprint = self.prepared(generation, principal)
        # Persist only authorization context, never JWTs or provider credentials.
        identity = {key:principal[key] for key in ("sub", "token_use", "campaigns")}
        payload["identity"] = identity
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            existing = session.exec(select(Job).where(Job.request_fingerprint==fingerprint, Job.status!="failed")).first()
            if existing:
                return existing
            reserve = sum(self.limits.euros(provider.cost_upper_bound(request), "USD") for request in requests)
            since = datetime.now(timezone.utc)-timedelta(days=1)
            user_count = session.exec(select(func.count()).select_from(Job).where(Job.owner_sub==principal["sub"], Job.created_at>=since)).one()
            if user_count >= self.limits.user_per_day:
                raise JobError("user_quota_exceeded")
            if generation.campaign_ref:
                count = session.exec(select(func.count()).select_from(Job).where(Job.campaign_ref==generation.campaign_ref, Job.created_at>=since)).one()
                if count >= self.limits.campaign_per_day:
                    raise JobError("campaign_quota_exceeded")
            reservations = session.exec(select(BudgetReservation)).all()
            committed = sum(r.actual_eur_micros if r.status=="settled" else r.estimated_eur_micros for r in reservations)
            if committed+reserve > self.limits.euros(self.limits.global_eur, "EUR"):
                raise JobError("budget_exceeded")
            job = Job(owner_sub=principal["sub"], campaign_ref=generation.campaign_ref, request_fingerprint=fingerprint, request=payload)
            session.add(job)
            session.flush()
            session.add(BudgetReservation(job_id=job.id, estimated_eur_micros=reserve))
            session.commit()
            session.refresh(job)
            return job

    def get(self, ident: str, principal: dict) -> Job | None:
        if "media:read" not in principal.get("scope", []):
            raise JobError("forbidden")
        try:
            if str(UUID(ident)) != ident:
                return None
        except ValueError:
            return None
        with Session(self.store.engine) as session:
            job = session.get(Job, "job/"+ident)
        if job is None:
            return None
        role = principal.get("campaigns", {}).get(job.campaign_ref)
        owner = principal["token_use"] != "service" and principal["sub"]==job.owner_sub and (not job.campaign_ref or role in ("player","gm"))
        return job if owner or role=="gm" else None

    async def wait(self, ident, principal, seconds=0):
        if type(seconds) is not int or not 0 <= seconds <= 30:
            raise JobError("invalid_wait")
        deadline = asyncio.get_running_loop().time()+seconds
        while True:
            job = await asyncio.to_thread(self.get, ident, principal)
            remaining = deadline-asyncio.get_running_loop().time()
            if job is None or job.status in ("done","failed") or remaining <= 0:
                return job
            await asyncio.sleep(min(0.1, remaining))

    def claim(self):
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            job = session.exec(select(Job).where(Job.status=="queued").order_by(Job.created_at, Job.id)).first()
            if job is None:
                return None
            job.status="running"
            job.updated_at=datetime.now(timezone.utc)
            session.add(job)
            session.commit()
            session.refresh(job)
            return job

    def finish(self, ident, *, assets=None, error=None, actual=None, release=False):
        with Session(self.store.engine) as session:
            job=session.get(Job,ident)
            reservation=session.get(BudgetReservation,ident)
            job.status="done" if assets else "failed"
            job.asset_ids=[asset.id for asset in assets] if assets else []
            job.error_code=error
            job.updated_at=datetime.now(timezone.utc)
            if actual is not None:
                reservation.actual_eur_micros=actual
                reservation.status="settled"
            elif release:
                reservation.actual_eur_micros=0
                reservation.status="settled"
            session.add(job)
            session.add(reservation)
            session.commit()

    async def run_one(self):
        job=await asyncio.to_thread(self.claim)
        if job is None:
            return False
        sent=False
        actual=None
        try:
            payload=job.request
            await self.authorize(payload["identity"], job.campaign_ref)
            provider=self.providers.get(payload["provider"])
            if provider is None or (provider.name,provider.model,provider.config_version)!=(payload["provider_name"],payload["model"],payload["provider_version"]):
                raise JobError("provider_configuration_changed")
            speech=payload.get("kind")=="speech"
            if not speech and not isinstance(provider, FakeImageProvider):
                if payload["model"] not in getattr(self.providers, "image_models", ()) or not isinstance(provider, OpenRouterImageProvider):
                    raise JobError("model_not_approved")
            requests=([SpeechRequest.model_validate(segment) for segment in payload["segments"]] if speech
                      else [ImageRequest.model_validate(payload["image"])])
            segment_bounds=[self.limits.euros(provider.cost_upper_bound(request),"USD") for request in requests]
            current_bound=sum(segment_bounds)
            with Session(self.store.engine) as session:
                reserved=session.get(BudgetReservation,job.id).estimated_eur_micros
                reservations=session.exec(select(BudgetReservation)).all()
                committed=sum(r.actual_eur_micros if r.status=="settled" else r.estimated_eur_micros for r in reservations)
            if committed > self.limits.euros(self.limits.global_eur,"EUR"):
                raise JobError("budget_exceeded")
            if current_bound > reserved:
                raise JobError("budget_exceeded")
            entries=[]
            known_actual=0
            for index,request in enumerate(requests):
                await self.authorize(payload["identity"],job.campaign_ref)
                sent=True
                actual=None
                result=await provider.generate(request)
                segment_actual=self.limits.euros(result.cost_amount,result.cost_currency)
                known_actual+=segment_actual
                actual=known_actual
                if segment_actual > segment_bounds[index] or actual > reserved or result.provider!=provider.name or result.model!=provider.model:
                    raise JobError("provider_contract_violation")
                parameters={"provider_config_version":provider.config_version, "style":payload["style"],
                            "request":request.model_dump(mode="json")}
                if speech:
                    parameters.update(index=index,segment_count=len(requests),duration_seconds=validate_audio(result.content,result.mime))
                entries.append((result.content,dict(
                    type="voice" if speech else request.type, mime=result.mime, request_fingerprint=job.request_fingerprint,
                    owner_sub=job.owner_sub, campaign_ref=job.campaign_ref, universe_ref=payload["universe_ref"],
                    prompt=request.text if speech else request.prompt, provider=result.provider, model=result.model, lang=request.lang,
                    cost_amount=result.cost_amount, cost_currency=result.cost_currency, provenance=payload["provenance"],
                    generation_parameters=parameters)))
            assets=await asyncio.to_thread(self.store.create_many,entries)
            await asyncio.to_thread(self.finish,job.id,assets=assets,actual=actual)
        except asyncio.CancelledError:
            # No automatic replay of an interrupted, possibly billable call.
            await asyncio.to_thread(self.finish,job.id,error="worker_interrupted",release=not sent,actual=actual)
            raise
        except (JobError,ProviderError) as exc:
            await asyncio.to_thread(self.finish,job.id,error=exc.code,release=not sent,actual=actual)
        except Exception:
            await asyncio.to_thread(self.finish,job.id,error="generation_failed",release=not sent,actual=actual)
        return True

    def recover(self):
        with Session(self.store.engine) as session:
            for job in session.exec(select(Job).where(Job.status=="running")).all():
                job.status="failed"
                job.error_code="worker_interrupted"
                job.updated_at=datetime.now(timezone.utc)
                session.add(job)
            session.commit()

    async def start(self):
        if self.task is not None:
            return
        path=self.store.settings.data_dir/"worker.lock"
        descriptor=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        lock=os.fdopen(descriptor,"w")
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            await asyncio.to_thread(self.recover)
        except asyncio.CancelledError:
            lock.close()
            raise
        except Exception:
            lock.close()
            raise JobError("worker_already_running") from None
        self.lock_file=lock
        async def loop():
            while True:
                if not await self.run_one():
                    await asyncio.sleep(0.1)
        self.task=asyncio.create_task(loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            finally:
                self.task=None
                self.lock_file.close()
                self.lock_file=None
