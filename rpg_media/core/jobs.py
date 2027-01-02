from __future__ import annotations

import asyncio
from dataclasses import dataclass
from copy import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import fcntl
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, text, inspect
from sqlmodel import Session, SQLModel, select

from rpg_media.providers.animation import MAX_SECONDS as ANIMATION_MAX_SECONDS, AnimationProvider, AnimationRequest, validate_video
from rpg_media.providers.images import (CloudflareImageProvider, FakeImageProvider, ImageProvider, ImageRequest,
                                        OpenRouterImageProvider, PROMPT_MAX, ProviderError)
from rpg_media.providers.registry import image_provider_key
from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
from rpg_media.providers.local_gpu import LocalGpu, LocalImageProvider, LocalMusicProvider, LocalSpeechProvider
from rpg_media.providers.music import MusicProvider, MusicRequest
from rpg_media.providers.speech import FakeSpeechProvider, SpeechProvider, SpeechRequest, VoiceCatalog, split_text, validate_audio
from rpg_media.providers.sound_banks import SoundBank, SoundRequest
from .observability import CONTEXT, LOGGER, begin, bind, current_request_id
from .game_activity import GameActivity
from .sante import AI_PROVIDERS
from .models import Asset, BudgetReservation, CampaignMediaPolicy, CloudflareNeurons, Job, LiveSpeechSpend
from .storage import AssetStore
from .art_direction import no_art_direction
from .styles import StyleCatalog
from .personal import PersonalModel, PersonalReservation, credential_cipher, personal_view
from rpg_media.providers.personal_image import PersonalImageProvider, validate_personal_key


# CDC Musique générée en local (MG-3, ID-11) : la musique passe après tout job voix ou image, jamais pendant une partie.
# Le portrait animé (identité des PNJ, ID-14) aussi : il suit la génération par lot, la nuit, jamais en direct.
MUSIC_PRIORITY = -1
# « background » (direction artistique par univers, lot 4, §7) : images regénérées après un changement de style, au même
# rang que la musique, et retenues comme elle pendant une partie sur le PC de calcul.
PRIORITIES = {"normal": 0, "anticipated": 1, "background": MUSIC_PRIORITY}
BACKGROUND_KINDS = ("music", "animation")
MUSIC_HOLD_SECONDS = 60.0  # partie en cours : la musique attend, le hub est relu au plus une fois par minute


SONG_SUBMITTER = "service/codex"  # seul demandeur des chansons (docs/music.md, lot 5)

class JobError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Generation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: ImageRequest | None = None
    speech: SpeechRequest | None = None
    sound: SoundRequest | None = None
    music: MusicRequest | None = None
    animation: AnimationRequest | None = None
    provider: str = Field(min_length=1, max_length=100)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    campaign_ref: str | None = Field(default=None, pattern=r"^campaign/[a-zA-Z0-9_-]+$", max_length=200)
    universe_ref: str | None = Field(default=None, max_length=300)
    # CDC Direction artistique par univers, lot 3 (DAU-12) : PNJ, lieu ou scène dont on génère l'image, pour sa précision
    # de style. Hors de l'empreinte : seule une précision lue y entre (art_direction.py).
    subject_ref: str | None = Field(default=None, pattern=r"^codex:(npc|location|scene)/[a-z0-9]+(?:[_-][a-z0-9]+)*$",
                                    max_length=300)
    style_id: str | None = Field(default=None, max_length=200)
    personal_model_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    provenance: dict = Field(default_factory=dict)
    # CDC Accès rapide aux tables, lot 5 (ART-15) : hors de l'empreinte, une demande anticipée et la demande réelle
    # qui la suit donnent le même job.
    priority: Literal["normal", "anticipated", "background"] = "normal"

    @model_validator(mode="after")
    def bounded_provenance(self):
        if [self.image, self.speech, self.sound, self.music, self.animation].count(None) != 4:
            raise ValueError("Exactly one generation kind required")
        if self.image is None and (self.style_id is not None or self.subject_ref is not None):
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
        return self


class CampaignPolicyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_model: str | None = Field(default=None, min_length=1, max_length=200)
    speech_model: str | None = Field(default=None, min_length=1, max_length=200)
    responsible_sub: str | None = Field(default=None, pattern=r"^user/[a-zA-Z0-9_-]+$", max_length=200)


@dataclass(frozen=True)
class Limits:
    global_eur: Decimal = Decimal("0")
    user_per_day: int = 100
    campaign_per_day: int = 500
    # Studio preparation (CDC Préparation du scénario): a whole universe, scene by scene, outside any campaign.
    prepare_per_day: int = 2000
    # Explicit deployment configuration; never guessed from online exchange rates.
    usd_to_eur: Decimal | None = None

    @classmethod
    def from_env(cls):
        rate = os.environ.get("MEDIA_USD_TO_EUR")
        return cls(Decimal(os.environ.get("MEDIA_BUDGET_EUR", "0")),
                   int(os.environ.get("MEDIA_USER_DAILY_QUOTA", "100")),
                   int(os.environ.get("MEDIA_CAMPAIGN_DAILY_QUOTA", "500")),
                   int(os.environ.get("MEDIA_PREPARE_DAILY_QUOTA", "2000")),
                   Decimal(rate) if rate else None)

    def __post_init__(self):
        if (not self.global_eur.is_finite() or self.global_eur < 0 or self.global_eur > Decimal("1000000000")
                or self.user_per_day < 1 or self.campaign_per_day < 1 or self.prepare_per_day < 1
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

UNIVERSE_REF = re.compile(r"codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*")


def preparing(principal, campaign) -> bool:
    """Studio preparation authority (CDC Préparation du scénario, lot 2): a *service* token carrying ``media:prepare``,
    outside any campaign. The hub issues this scope only to service accounts (rpg-gm-agents, rpg-codex), never to a
    human; the produced assets belong to a universe and stay unreadable by players and campaign services."""
    return (principal.get("token_use") == "service" and not campaign
            and "media:prepare" in (principal.get("scope") or []))


async def unavailable_membership(principal, campaign):
    raise JobError("hub_unavailable")


def utc_day():
    """Jour du quota gratuit de Cloudflare, remis à zéro à 00:00 UTC."""
    return datetime.now(timezone.utc).date().isoformat()


def committed_micros(session):
    """Global platform spend: job reservations plus live (table) speech; both share MEDIA_BUDGET_EUR."""
    reservations = session.exec(select(BudgetReservation)).all()
    live = session.exec(select(func.coalesce(func.sum(LiveSpeechSpend.estimated_eur_micros), 0))).one()
    return sum(r.actual_eur_micros if r.status=="settled" else r.estimated_eur_micros for r in reservations) + live


class JobQueue:
    def __init__(self, store: AssetStore, providers: dict[str, ImageProvider | SpeechProvider], *,
                 membership: Membership = unavailable_membership, limits: Limits = Limits(), styles=None, voices=None,
                 game_activity=None, art_directions=None):
        self.store, self.providers, self.membership, self.limits = store, providers, membership, limits
        # Fiche « direction artistique » de l'univers, lue à chaque génération d'image (art_direction.py, DAU-5).
        self.art_directions = art_directions or no_art_direction
        # Partie en cours ? (musique générée, MG-3) ; sans contrôle configuré, la musique locale attend toujours.
        self.game_activity = game_activity or GameActivity(None, None)
        self.background_hold = 0.0
        self.recordings: Any = None  # transcription de séance (saisie vocale, lot 5), posée par l'application
        from .visibility import AssetVisibility
        self.visibility = AssetVisibility(store, self)
        self.styles = styles or StyleCatalog()
        self.voices = voices or VoiceCatalog()
        self.cipher = credential_cipher()
        # FIP-9 : texte chiffré de la clé OpenRouter d'un membre, lu dans le hub (None : option personnelle indisponible).
        self.hub_key = getattr(membership, 'member_key', None)
        self.personal_transport = None
        self.task = None
        self.lock_file = None
        SQLModel.metadata.create_all(store.engine)
        with store.engine.begin() as connection:
            columns = {column["name"] for column in inspect(connection).get_columns("campaignmediapolicy")}
            if "speech_model" not in columns:
                connection.execute(text("ALTER TABLE campaignmediapolicy ADD COLUMN speech_model VARCHAR"))
            personal_columns = {column["name"] for column in inspect(connection).get_columns("personalreservation")}
            if "observed_usd" not in personal_columns:
                connection.execute(text("ALTER TABLE personalreservation ADD COLUMN observed_usd VARCHAR"))
            if "priority" not in {column["name"] for column in inspect(connection).get_columns("job")}:
                connection.execute(text("ALTER TABLE job ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"))
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS active_job_fingerprint ON job(request_fingerprint) WHERE status != 'failed'"))

    async def personal_authorize(self, principal):
        if principal.get('token_use') != 'user':
            raise JobError('forbidden')
        await self.authorize(principal, None)
        if self.cipher is None:
            raise JobError('personal_models_disabled')

    async def list_personal(self, principal):
        await self.personal_authorize(principal)
        with Session(self.store.engine) as session:
            profiles = session.exec(select(PersonalModel).where(PersonalModel.owner_sub == principal['sub'])).all()
            return {'items': [personal_view(profile) for profile in profiles]}

    async def member_key(self, owner_sub):
        """La clé du membre, déchiffrée au moment de l'appel avec la clé maître partagée ; jamais stockée ici."""
        if self.hub_key is None:
            raise JobError('personal_credential_unavailable')
        ciphertext = await self.hub_key(owner_sub)
        try:
            return self.cipher.decrypt(ciphertext.encode()).decode()
        except Exception:
            raise JobError('personal_credential_unavailable') from None

    def personal_factory(self, profile, key, *, remaining_budget_usd=None):
        try:
            if profile.kind == 'image':
                provider = PersonalImageProvider(api_key=key, model=profile.model, transport=self.personal_transport,
                                                  max_bytes=self.store.settings.max_asset_bytes)
            else:
                from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
                provider = OpenRouterSpeechProvider(api_key=key, model=profile.model, free=False,
                    transport=self.personal_transport, max_bytes=self.store.settings.max_asset_bytes)
            provider.approved_limit_usd = Decimal(profile.budget_usd)
            provider.remaining_budget_usd = remaining_budget_usd if remaining_budget_usd is not None else Decimal(profile.budget_usd)
            provider.config_version = profile.version
            return provider
        except Exception:
            raise JobError('personal_credential_unavailable') from None

    async def personal_provider(self, ident, principal, *, version=None, remaining_budget_usd=None):
        await self.personal_authorize(principal)
        with Session(self.store.engine) as session:
            profile = session.get(PersonalModel, ident)
            records = session.exec(select(PersonalReservation).where(PersonalReservation.profile_id == ident)).all()
            spent = sum(Decimal(record.actual_usd or '0') for record in records)
        if not profile or profile.owner_sub != principal['sub']:
            raise JobError('forbidden')
        if not profile.active or (version is not None and profile.version != version):
            raise JobError('personal_model_revoked')
        available = Decimal(profile.budget_usd) - spent
        if remaining_budget_usd is not None:
            available = min(available, remaining_budget_usd)
        if available <= 0:
            raise JobError('personal_budget_exceeded')
        provider = self.personal_factory(profile, await self.member_key(profile.owner_sub), remaining_budget_usd=available)
        await provider.validate_model()
        # Speech validate_model checks the native key cap itself.
        if profile.kind == 'image':
            await validate_personal_key(provider)
        return profile, provider

    async def save_personal(self, body, principal, ident=None):
        await self.personal_authorize(principal)
        spent = Decimal("0")
        if ident:
            with Session(self.store.engine) as session:
                records = session.exec(select(PersonalReservation).where(PersonalReservation.profile_id == ident)).all()
                spent = sum(Decimal(record.actual_usd or "0") for record in records)
                existing = session.get(PersonalModel, ident)
                if not existing or existing.owner_sub != principal['sub']:
                    raise JobError('forbidden')
        key = await self.member_key(principal['sub'])
        if any(hmac.compare_digest(key, value) for value in (os.environ.get('OPENROUTER_API_KEY', ''),) if value):
            raise JobError('operator_key_forbidden')
        profile = PersonalModel(owner_sub=principal['sub'], kind=body.kind, model=body.model, ciphertext='',
                                budget_usd=str(body.budget_usd))
        available = body.budget_usd-spent
        if available <= 0:
            raise JobError("personal_budget_exceeded")
        provider = self.personal_factory(profile, key, remaining_budget_usd=available)
        await provider.validate_model()
        if profile.kind == 'image':
            await validate_personal_key(provider)
        await self.personal_authorize(principal)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            if ident:
                existing = session.get(PersonalModel, ident)
                if not existing or existing.owner_sub != principal['sub']:
                    raise JobError('forbidden')
                profile.id = ident
                profile.version = existing.version + 1
                # Replace under the same id so old reservations remain accounted.
                for key in ('kind', 'model', 'ciphertext', 'budget_usd', 'version', 'active'):
                    setattr(existing, key, getattr(profile, key))
                profile = existing
            session.add(profile)
            session.commit()
            session.refresh(profile)
            return personal_view(profile)

    async def delete_personal(self, ident, principal):
        await self.personal_authorize(principal)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            profile = session.get(PersonalModel, ident)
            if not profile or profile.owner_sub != principal['sub']:
                raise JobError('forbidden')
            profile.active = False
            profile.version += 1
            profile.ciphertext = ''
            session.add(profile)
            session.commit()
            return {'id': ident, 'active': False}

    async def authorize(self, principal, campaign, *, submitting=False):
        if submitting and "media:generate" not in principal.get("scope", []):
            raise JobError("forbidden")
        expected = principal.get("campaigns", {}).get(campaign) if campaign else "active"
        prepare = preparing(principal, campaign)
        if (campaign and expected not in ("gm", "player")) or (principal.get("token_use") == "service" and not prepare
                                                               and (not campaign or expected != "gm")):
            raise JobError("forbidden")
        try:
            current = await self.membership(principal, campaign)
        except JobError:
            raise
        except Exception:
            raise JobError("hub_unavailable") from None
        if current != expected:
            raise JobError("forbidden")
        return "prepare" if prepare else current

    def image_policy(self, campaign):
        with Session(self.store.engine) as session:
            return session.get(CampaignMediaPolicy, campaign) if campaign else None

    def policy_view(self, campaign):
        policy = self.image_policy(campaign)
        default = getattr(self.providers, "default_image_model", None)
        return {"campaign_ref": campaign, "responsible_sub": policy.responsible_sub if policy else None,
                "image_model": policy.image_model if policy else None,
                "effective_image_model": (policy.image_model if policy else None) or default,
                "speech_model": policy.speech_model if policy else None,
                "effective_speech_model": (policy.speech_model if policy else None) or getattr(self.providers, "default_speech_model", None),
                "approved_speech_models": list(getattr(self.providers, "speech_models", ())),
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
        if "speech_model" in patch.model_fields_set and patch.speech_model is not None:
            await self.approved_speech_provider(patch.speech_model, verify_free=True)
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

    async def approved_speech_provider(self, model, *, verify_free=False):
        from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
        from rpg_media.providers.registry import speech_provider_key
        provider = self.providers.get(speech_provider_key(model))
        if model not in getattr(self.providers, 'speech_models', ()):
            raise JobError('model_not_approved')
        if not isinstance(provider, OpenRouterSpeechProvider) or provider.model != model:
            raise JobError('provider_unavailable')
        if verify_free:
            await provider.validate_model()
        return provider

    async def resolve_generation(self, generation):
        if generation.personal_model_id:
            return generation
        if generation.animation is not None:
            if generation.provider == "default":
                generation = generation.model_copy(update={"provider": "local-animation"})
            provider = self.providers.get(generation.provider)
            if not isinstance(provider, AnimationProvider):
                raise JobError("provider_unavailable" if provider is None else "unsupported_operation")
            if generation.model is not None and generation.model != provider.model:
                raise JobError("model_not_approved")
            return generation
        if generation.music is not None:
            if generation.provider == "default":
                generation = generation.model_copy(update={"provider": "local-music"})
            provider = self.providers.get(generation.provider)
            if not isinstance(provider, MusicProvider):
                raise JobError("provider_unavailable" if provider is None else "unsupported_operation")
            if generation.model is not None and generation.model != provider.model:
                raise JobError("model_not_approved")
            return generation
        if generation.sound is not None:
            if generation.provider == "default":
                generation = generation.model_copy(update={"provider": "sound-banks"})
            provider = self.providers.get(generation.provider)
            if not isinstance(provider, SoundBank):
                raise JobError("provider_unavailable" if provider is None else "unsupported_operation")
            if generation.model is not None and generation.model != provider.model:
                raise JobError("model_not_approved")
            return generation
        if generation.image is None:
            from rpg_media.providers.speech import FakeSpeechProvider
            from rpg_media.providers.registry import speech_provider_key
            from rpg_media.providers.piper_speech import PiperSpeechProvider
            from rpg_media.providers.speech import OpenAISpeechProvider
            if generation.provider == 'default' and generation.speech.identity_voice:
                return await self.resolve_identity_voice(generation)
            if generation.provider == 'default':
                # Piper is the free default once the operator configured it; otherwise the approved OpenRouter list.
                piper = self.providers.get('piper-speech')
                generation = generation.model_copy(update={'provider': 'piper-speech' if isinstance(piper, PiperSpeechProvider) else 'openrouter-speech'})
            provider = self.providers.get(generation.provider)
            if isinstance(provider, FakeSpeechProvider) and generation.model is None:
                return generation
            # Piper is local and free; OpenAI exists only when the operator enabled the paid option (budget-bound).
            if (generation.provider, type(provider)) in (('piper-speech', PiperSpeechProvider), ('openai-speech', OpenAISpeechProvider),
                                                          ('local-speech', LocalSpeechProvider)):
                if generation.model is not None and generation.model != provider.model:
                    raise JobError('model_not_approved')
                return generation
            if generation.provider != 'openrouter-speech':
                raise JobError('provider_unavailable' if provider is None else 'model_not_approved')
            policy = self.image_policy(generation.campaign_ref)
            model = generation.model or (policy.speech_model if policy else None) or getattr(self.providers, 'default_speech_model', None)
            if model is None:
                raise JobError('provider_unavailable')
            await self.approved_speech_provider(model)
            return generation.model_copy(update={'provider': speech_provider_key(model), 'model': model})
        if generation.provider == "default":
            # YVE-495 : un portrait va à Cloudflare (gratuit) tant que le quota du jour le permet, puis au PC local ;
            # Cloudflare configuré et épuisé sans PC : refus clair jusqu'à 00:00 UTC, jamais un autre fournisseur.
            cloudflare = self.providers.get("cloudflare-image")
            image = generation.image
            if not (isinstance(cloudflare, CloudflareImageProvider) and generation.model is None and image.type == "portrait"
                    and (image.width, image.height) in cloudflare.supported_sizes):
                cloudflare = None
            if cloudflare is not None and await asyncio.to_thread(self.neurons_left, cloudflare) >= cloudflare.neurons(generation.image):
                return generation.model_copy(update={"provider": "cloudflare-image"})
            local = self.providers.get("local-image")
            if isinstance(local, LocalImageProvider) and generation.model in (None, local.model):
                if await local.available():
                    return generation.model_copy(update={"provider": "local-image"})
                AI_PROVIDERS.relay("local-image", "image", generation.campaign_ref)
            if cloudflare is not None:
                raise JobError("daily_quota_exhausted")
            generation = generation.model_copy(update={"provider": "openrouter-image"})
        provider = self.providers.get(generation.provider)
        if isinstance(provider, FakeImageProvider) and generation.model is None:
            return generation
        if isinstance(provider, CloudflareImageProvider) and generation.provider == "cloudflare-image":
            if generation.model is not None and generation.model != provider.model:
                raise JobError("model_not_approved")
            return generation
        if isinstance(provider, LocalImageProvider) and generation.provider == "local-image":
            if generation.model is not None and generation.model != provider.model:
                raise JobError("model_not_approved")
            return generation
        if generation.provider != "openrouter-image":
            raise JobError("provider_unavailable" if provider is None else "model_not_approved")
        policy = self.image_policy(generation.campaign_ref)
        model = generation.model or (policy.image_model if policy else None) or getattr(self.providers, "default_image_model", None)
        if model is None:
            raise JobError("provider_unavailable")
        await self.approved_image_provider(model)
        return generation.model_copy(update={"provider": image_provider_key(model), "model": model})

    async def resolve_identity_voice(self, generation):
        """NPC voice (identité des PNJ, ID-6/ID-7): the local server when it answers, otherwise a generic voice."""
        from rpg_media.providers.piper_speech import PiperSpeechProvider
        from rpg_media.providers.speech import OpenAISpeechProvider
        local = self.providers.get('local-speech')
        if isinstance(local, LocalSpeechProvider) and await local.available():
            return generation.model_copy(update={'provider': 'local-speech'})
        if generation.speech.voice_design is not None:
            # No remote equivalent of voice design: candidates wait for the local server (ID-9, night batches).
            raise JobError('provider_unavailable')
        policy = self.image_policy(generation.campaign_ref)
        # Free first (approved OpenRouter model, then Piper), the operator's paid OpenAI option last; each in its format.
        fallbacks = [(name, audio) for name, audio, available in (
            ('openrouter-speech', 'mp3', bool((policy and policy.speech_model) or getattr(self.providers, 'default_speech_model', None))),
            ('piper-speech', 'wav', isinstance(self.providers.get('piper-speech'), PiperSpeechProvider)),
            ('openai-speech', 'wav', isinstance(self.providers.get('openai-speech'), OpenAISpeechProvider))) if available]
        if not fallbacks:
            raise JobError('provider_unavailable')
        if isinstance(local, LocalSpeechProvider):
            AI_PROVIDERS.relay('local-speech', 'speech', generation.campaign_ref)
        name, audio = fallbacks[0]
        # A remote voice cannot clone: the line is spoken with a generic voice and cached under its own fingerprint.
        speech = generation.speech.model_copy(update={'reference_asset_id': None, 'reference_text': None, 'seed': None,
                                                      'emotion': None, 'format': audio})
        return await self.resolve_generation(generation.model_copy(update={'provider': name, 'model': None, 'speech': speech}))

    def reference_voice(self, ident, principal, campaign_ref):
        """A reference voice the caller controls (owner, GM or preparation service, never a player), from this campaign
        or from outside any campaign (Studio preparation, the creator's own voices)."""
        asset = self.store.get(ident.removeprefix('asset/'), principal)
        roles = principal['campaigns']
        if (asset is None or asset.type != 'voice' or asset.mime != 'audio/wav'
                or 'player' in (roles.get(campaign_ref), roles.get(asset.campaign_ref))
                or asset.campaign_ref not in (None, campaign_ref)):
            raise JobError('reference_not_found')
        return asset

    def reference_audio(self, reference):
        with Session(self.store.engine) as session:
            asset = session.get(Asset, reference['asset_id'])
        if asset is None or asset.content_sha256 != reference['sha256']:
            raise JobError('reference_not_found')
        return self.store.blob_path(asset).read_bytes()

    def prepared(self, generation: Generation, principal, personal_provider=None, art=None):
        provider = personal_provider or self.providers.get(generation.provider)
        if provider is None:
            raise JobError("provider_unavailable")
        if generation.image is not None:
            if not isinstance(provider,ImageProvider):
                raise JobError("unsupported_operation")
            image, style = self.styles.apply(generation.image, generation.style_id, generation.universe_ref, art)
            if art is not None and art.precision is not None and len(image.prompt) > PROMPT_MAX:
                # Trop longue avec la précision de l'élément (lot 3) : la fiche seule, puis la charte.
                art = art.without_precision()
                image, style = self.styles.apply(generation.image, generation.style_id, generation.universe_ref, art)
            if art is not None and len(image.prompt) > PROMPT_MAX:
                # §7 : une demande que la charte accepte n'échoue jamais à cause de la fiche ; trop longue avec elle,
                # elle part sous la charte.
                art = None
                image, style = self.styles.apply(generation.image, generation.style_id, generation.universe_ref)
            image = ImageRequest.model_validate(image.model_dump())
            requests=[image]
            content={"image":image.model_dump(mode="json"),"input_prompt":generation.image.prompt}
            kind="image"
        elif generation.music is not None:
            if not isinstance(provider,MusicProvider):
                raise JobError("unsupported_operation")
            requests=[generation.music]
            content={"music":generation.music.model_dump(mode="json")}
            style=None
            kind="music"
        elif generation.animation is not None:
            if not isinstance(provider,AnimationProvider):
                raise JobError("unsupported_operation")
            requests=[cast(Any,generation.animation)]
            content={"animation":self.animation_sources(generation.animation,principal,generation.universe_ref)}
            style=None
            kind="animation"
        elif generation.sound is not None:
            if not isinstance(provider,SoundBank):
                raise JobError("unsupported_operation")
            requests=[generation.sound]
            content={"sound":generation.sound.fingerprint_dump()}
            style=None
            kind="sound"
        else:
            if not isinstance(provider,SpeechProvider):
                raise JobError("unsupported_operation")
            speech=SpeechRequest.model_validate(self.voices.apply(generation.speech,generation.campaign_ref).model_dump())
            requests=[speech.model_copy(update={"text":segment}) for segment in split_text(speech.text,provider.max_characters)]
            content={"speech":speech.model_dump(mode="json"),"input_text":generation.speech.text,
                     "segments":[request.model_dump(mode="json") for request in requests]}
            if speech.identity_voice:
                if not isinstance(provider,(LocalSpeechProvider,FakeSpeechProvider)):
                    raise JobError("unsupported_operation")
                if speech.voice_design is not None and len(requests)>1:
                    raise JobError("speech_too_long")
                if speech.reference_asset_id is not None:
                    # The reference content enters the fingerprint: a replaced reference voice regenerates the lines.
                    reference=self.reference_voice(speech.reference_asset_id,principal,generation.campaign_ref)
                    content["reference"]={"asset_id":reference.id,"sha256":reference.content_sha256}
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
        if art is not None:
            # DAU-8 : la version de la fiche entre dans l'empreinte (nouvelle fiche, nouveau job) ; absente sous la
            # charte, pour que les empreintes d'avant le lot 1 restent les mêmes.
            payload["art_direction"] = art.used()
        if generation.personal_model_id:
            payload["personal_model_id"] = generation.personal_model_id
            payload["personal_version"] = personal_provider.config_version
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",",":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        return provider, requests, payload, fingerprint

    async def submit(self, generation: Generation, principal: dict, *, delegator: dict | None = None) -> Job:
        prepare = await self.authorize(principal, generation.campaign_ref, submitting=True) == "prepare"
        restyle = (generation.priority == "background" and generation.image is not None
                   and (delegator or {}).get("sub") == "service/characters")
        if (generation.priority != "normal" or generation.music is not None or generation.animation is not None) \
                and not prepare and not restyle:
            # Seule la préparation (service media:prepare) passe devant la file, génère de la musique (MG-3) ou anime
            # un portrait (ID-14). Characters fait refaire un portrait au style de l'univers en arrière-plan
            # (direction artistique par univers, lot 5 : jamais devant la file).
            raise JobError("forbidden")
        if generation.music is not None and generation.music.song is not None and principal.get("sub") != SONG_SUBMITTER:
            # Chansons (lot 5, MG-13) : seul le codex, qui tient la validation des paroles par le créateur, les soumet.
            raise JobError("forbidden")
        if prepare and (generation.personal_model_id or delegator is not None
                        or not UNIVERSE_REF.fullmatch(generation.universe_ref or "")):
            raise JobError("universe_required" if not generation.personal_model_id and delegator is None else "forbidden")
        generation = await self.resolve_generation(generation)
        personal = None
        if generation.personal_model_id:
            personal, provider = await self.personal_provider(generation.personal_model_id, principal)
            if personal.kind != ('image' if generation.image else 'speech'):
                raise JobError('unsupported_operation')
            generation = generation.model_copy(update={'provider': 'personal-openrouter', 'model': personal.model})
        else:
            provider = None
        art = None
        # Fiche lue pour un compte de service (préparation, MJ IA), une carte que le codex demande pour le créateur après
        # avoir vérifié ses droits sur l'univers (délégant service/codex, universe_maps.py), ou une demande de campagne :
        # media a vérifié l'appartenance et le codex que la campagne est liée à l'univers. Un compte sans campagne n'a
        # aucun lien prouvé avec l'univers : ni la fiche ni sa révision ne lui parviennent (§7 Sécurité).
        if generation.image is not None and generation.universe_ref and (
                principal.get("token_use") == "service" or generation.campaign_ref
                or (delegator or {}).get("sub") == "service/codex"):
            # Précision de l'élément (lot 3) : jamais pour un joueur, qui lirait dans son image la précision d'un PNJ
            # caché et sonderait son existence par l'empreinte du job (§7). Sans subject_ref, l'appel du lot 1.
            subject = generation.subject_ref if generation.subject_ref and (
                principal.get("token_use") == "service" or (delegator or {}).get("sub") == "service/codex"
                or (principal.get("campaigns") or {}).get(generation.campaign_ref) == "gm") else None
            try:
                art = await self.art_directions(generation.universe_ref, generation.campaign_ref,
                                                **({"subject_ref": subject} if subject else {}))
            except Exception:
                art = None  # §7 Repli : sans fiche lisible, la charte commune
        provider, requests, payload, fingerprint = self.prepared(generation, principal, provider, art)
        # Persist only authorization context, never JWTs or provider credentials.
        identity = {key:principal[key] for key in ("sub", "token_use", "campaigns")}
        if prepare:
            # Kept so that the worker re-checks the same authority (and current hub activity) before the call.
            identity["scope"] = ["media:prepare"]
            payload["preparation"] = True
        payload["identity"] = identity
        if delegator is not None:
            # A delegated request must never deduplicate against an owner's direct job.
            delegation = {key:delegator[key] for key in ("sub", "token_use", "campaigns")}
            await self.authorize_character_delegator(delegation, generation.campaign_ref)
            payload['character_delegator'] = delegation
            fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                            ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        if personal:
            await self.authorize(principal, generation.campaign_ref, submitting=True)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            background = generation.music is not None or generation.animation is not None
            priority = MUSIC_PRIORITY if background else PRIORITIES[generation.priority]
            existing = session.exec(select(Job).where(Job.request_fingerprint==fingerprint, Job.status!="failed")).first()
            if existing:
                if existing.status == "queued" and existing.priority < priority:
                    existing.priority = priority  # une demande anticipée fait passer devant ; rien ne la fait redescendre
                    session.add(existing)
                    session.commit()
                    session.refresh(existing)
                return existing
            reserve = 0 if personal else sum(self.limits.euros(provider.cost_upper_bound(request), "USD") for request in requests)
            personal_remaining = None
            if personal:
                profile = session.get(PersonalModel, personal.id)
                if not profile.active or profile.version != personal.version:
                    raise JobError('personal_model_revoked')
                records = session.exec(select(PersonalReservation).where(PersonalReservation.profile_id == personal.id)).all()
                if any(record.status == 'reserved' for record in records):
                    raise JobError('personal_budget_reserved')
                personal_remaining = Decimal(profile.budget_usd) - sum(Decimal(record.actual_usd or '0') for record in records)
                if personal_remaining <= 0:
                    raise JobError('personal_budget_exceeded')
            self.admit(session, principal["sub"], generation.campaign_ref, reserve, prepare=prepare)
            # Outside the fingerprint: the worker reopens the submitting action's context for this job.
            job = Job(owner_sub=principal["sub"], campaign_ref=generation.campaign_ref, request_fingerprint=fingerprint,
                      request={**payload, "request_id": current_request_id()}, priority=priority)
            session.add(job)
            session.flush()
            session.add(BudgetReservation(job_id=job.id, estimated_eur_micros=reserve))
            if personal:
                session.add(PersonalReservation(job_id=job.id, profile_id=personal.id, reserved_usd=str(personal_remaining)))
            session.commit()
            session.refresh(job)
            return job

    def admit(self, session, owner, campaign, reserve, *, prepare=False):
        """Quotas glissants sur 24 heures et plafond global, dans la transaction de la soumission."""
        since = datetime.now(timezone.utc)-timedelta(days=1)
        # Une génération anticipée annulée (devenue improbable) ne compte pas : le groupe peut changer de chemin.
        user_count = session.exec(select(func.count()).select_from(Job).where(
            Job.owner_sub==owner, Job.created_at>=since,
            (Job.error_code.is_(None)) | (Job.error_code!="cancelled"))).one()
        if user_count >= (self.limits.prepare_per_day if prepare else self.limits.user_per_day):
            raise JobError("user_quota_exceeded")
        if campaign:
            count = session.exec(select(func.count()).select_from(Job).where(Job.campaign_ref==campaign, Job.created_at>=since)).one()
            if count >= self.limits.campaign_per_day:
                raise JobError("campaign_quota_exceeded")
        if committed_micros(session)+reserve > self.limits.euros(self.limits.global_eur, "EUR"):
            raise JobError("budget_exceeded")

    async def regenerate(self, ident: str, principal: dict, *, campaign_ref: str | None = None) -> Job:
        """CDC Messages d'erreur guidés, lot 2 (ME-12) : une image ou une voix de campagne en échec est regénérée en
        arrière-plan. La même demande repart pour le même propriétaire, avec l'autorité, les quotas et le budget d'une
        soumission ; le job en échec désigne sa regénération (`regenerated_by`). Un job abouti ou en cours est rendu tel
        quel, et une regénération déjà en file n'est jamais doublée."""
        if "media:generate" not in principal.get("scope", []):
            raise JobError("forbidden")
        job = await asyncio.to_thread(self.visible, ident, principal)
        if job is None or campaign_ref is not None and job.campaign_ref != campaign_ref:
            raise JobError("not_found")
        if job.status != "failed":
            return job
        payload = job.request
        if (not job.campaign_ref or payload.get("kind") not in ("image", "speech") or payload.get("personal_model_id")
                or payload.get("preparation") or "character_delegator" in payload):
            raise JobError("unsupported_operation")
        await self.authorize(principal, job.campaign_ref, submitting=True)
        # Rien n'est relancé au nom d'un propriétaire qui n'a plus son rôle dans la campagne.
        await self.authorize(payload["identity"], job.campaign_ref)
        provider = self.providers.get(payload["provider"])
        if provider is None or (provider.name, provider.model, provider.config_version) != (
                payload["provider_name"], payload["model"], payload["provider_version"]):
            raise JobError("provider_configuration_changed")
        requests = ([SpeechRequest.model_validate(segment) for segment in payload["segments"]]
                    if payload["kind"] == "speech" else [ImageRequest.model_validate(payload["image"])])
        reserve = sum(self.limits.euros(provider.cost_upper_bound(request), "USD") for request in requests)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            failed = session.get(Job, job.id)
            if failed.status != "failed":
                return failed
            existing = session.exec(select(Job).where(Job.request_fingerprint==failed.request_fingerprint,
                                                      Job.status!="failed")).first()
            if existing is None:
                self.admit(session, failed.owner_sub, failed.campaign_ref, reserve)
                request = {key: value for key, value in payload.items() if key != "regenerated_by"}
                existing = Job(owner_sub=failed.owner_sub, campaign_ref=failed.campaign_ref,
                               request_fingerprint=failed.request_fingerprint,
                               request={**request, "request_id": current_request_id(), "regenerated_from": failed.id})
                session.add(existing)
                session.flush()
                session.add(BudgetReservation(job_id=existing.id, estimated_eur_micros=reserve))
            failed.request = {**payload, "regenerated_by": existing.id}
            session.add(failed)
            session.commit()
            session.refresh(existing)
            return existing

    async def authorize_character_delegator(self, delegator, campaign):
        # service/characters (portraits) or service/codex (universe maps, never inside a campaign).
        if (not isinstance(delegator, dict) or delegator.get('sub') not in ('service/characters', 'service/codex')
                or delegator['sub'] == 'service/codex' and campaign is not None
                or delegator.get('token_use') != 'service' or not isinstance(delegator.get('campaigns'), dict)
                or delegator['campaigns'] != ({campaign:'gm'} if campaign else {})):
            raise JobError('forbidden')
        try:
            if await self.membership(delegator, None) != 'active':
                raise JobError('forbidden')
            if campaign and await self.membership(delegator, campaign) != 'gm':
                raise JobError('forbidden')
        except JobError:
            raise
        except Exception:
            raise JobError('hub_unavailable') from None

    def get(self, ident: str, principal: dict) -> Job | None:
        if "media:read" not in principal.get("scope", []):
            raise JobError("forbidden")
        return self.visible(ident, principal)

    def visible(self, ident: str, principal: dict) -> Job | None:
        """Le job, s'il est lisible par ce principal : propriétaire, préparateur ou MJ de sa campagne."""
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
        prepare = preparing(principal, job.campaign_ref) and principal["sub"] == job.owner_sub
        return job if owner or prepare or role=="gm" else None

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

    async def cancel(self, ident: str, principal: dict) -> Job | None:
        """CDC Accès rapide aux tables, lot 5 (ART-15) : le demandeur annule une génération anticipée devenue improbable
        tant qu'elle attend en file ; rien n'est parti chez le fournisseur, sa réservation est rendue. Un job déjà en
        cours ou fait est rendu tel quel : son média reste pour plus tard (ART-18)."""
        if not {"media:generate", "media:prepare"} & set(principal.get("scope", [])):
            raise JobError("forbidden")
        job = await asyncio.to_thread(self.visible, ident, principal)
        if job is None or job.owner_sub != principal["sub"]:
            return None
        if job.priority < PRIORITIES["anticipated"]:
            raise JobError("not_cancellable")
        with self.store.engine.begin() as connection:
            # Conditionnel : le worker ne prend que les jobs en file, il ne peut plus réclamer celui-ci.
            queued = connection.execute(text("UPDATE job SET status = 'failed', error_code = 'cancelled' "
                                             "WHERE id = :id AND status = 'queued'"), {"id": job.id}).rowcount == 1
        if queued:
            await asyncio.to_thread(self.finish, job.id, error="cancelled", release=True)
        with Session(self.store.engine) as session:
            return session.get(Job, job.id)

    def claim(self, background=True):
        """Le prochain job : anticipés, puis ordinaires, puis musique (`background`), chacun dans l'ordre d'arrivée."""
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            query = select(Job).where(Job.status=="queued")
            if not background:
                query = query.where(Job.priority >= 0)
            job = session.exec(query.order_by(Job.priority.desc(), Job.created_at, Job.id)).first()
            if job is None:
                return None
            job.status="running"
            job.updated_at=datetime.now(timezone.utc)
            session.add(job)
            session.commit()
            session.refresh(job)
            return job

    def record_personal(self, ident, amount, *, observed=False):
        with Session(self.store.engine) as session:
            reservation = session.get(PersonalReservation, ident)
            if not observed:
                reservation.actual_usd = str(amount)
            reservation.observed_usd = str(amount)
            session.add(reservation)
            session.commit()

    def finish(self, ident, *, assets=None, error=None, actual=None, release=False, personal_actual=None):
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
            personal = session.get(PersonalReservation, ident)
            if personal is not None:
                if personal_actual is not None:
                    personal.actual_usd = str(personal_actual)
                    personal.status = 'settled'
                elif release:
                    personal.actual_usd = '0'
                    personal.status = 'settled'
                session.add(personal)
            session.add(job)
            session.add(reservation)
            session.commit()

    def requeue(self, ident, back=False):
        """Job musique en attente (partie en cours, job prioritaire arrivé, worker arrêté) : il repart en file avec ses
        versions déjà faites et reprend à la suivante."""
        with Session(self.store.engine) as session:
            job = session.get(Job, ident)
            job.status, job.updated_at = "queued", datetime.now(timezone.utc)
            if back:
                job.created_at = job.updated_at
            session.add(job)
            session.commit()

    async def run_one(self):
        job=await asyncio.to_thread(self.claim, time.monotonic() >= self.background_hold)
        if job is None:
            return False
        # Persisted job: its lines and outgoing calls carry the submitting request id (fresh one for older rows).
        context_token=begin(job.request.get("request_id") or str(uuid4()))
        bind(user_id=job.owner_sub)
        try:
            return await self.run_job(job)
        finally:
            CONTEXT.reset(context_token)

    async def run_job(self, job):
        sent=False
        provider=None
        actual=None
        personal_actual=None
        known_actual=0
        personal=False
        try:
            payload=job.request
            if 'character_delegator' in payload:
                await self.authorize_character_delegator(payload['character_delegator'], job.campaign_ref)
            await self.authorize(payload["identity"], job.campaign_ref)
            personal = payload.get('personal_model_id')
            if personal:
                profile, provider = await self.personal_provider(personal, payload['identity'], version=payload['personal_version'])
                with Session(self.store.engine) as session:
                    personal_reserved = Decimal(session.get(PersonalReservation, job.id).reserved_usd)
            else:
                provider=self.providers.get(payload["provider"])
                if isinstance(provider, (OpenRouterImageProvider, OpenRouterSpeechProvider)):
                    provider=copy(provider)
            if provider is None or (provider.name,provider.model,provider.config_version)!=(payload["provider_name"],payload["model"],payload["provider_version"]):
                raise JobError("provider_configuration_changed")
            if payload.get("kind")=="music":
                sent=True
                assets=await self.music_assets(job,payload,provider)
                if assets is None:
                    await asyncio.to_thread(self.requeue,job.id)
                    return False
                await asyncio.to_thread(self.finish,job.id,assets=assets,actual=0)
                return True
            if payload.get("kind")=="animation":
                sent=True
                assets=await self.animation_assets(job,payload,provider)
                if assets is None:
                    # En fin de file : une animation qui attend le PC ou la nuit ne retient pas une musique plus récente.
                    await asyncio.to_thread(self.requeue,job.id,back=True)
                    return False
                await asyncio.to_thread(self.finish,job.id,assets=assets,actual=0)
                return True
            if payload.get("kind")=="image" and job.priority<0 and isinstance(provider,LocalGpu) \
                    and not await self.game_activity.free():
                # Regénération après un changement de style (priorité « background ») : jamais pendant une partie.
                self.background_hold=time.monotonic()+MUSIC_HOLD_SECONDS
                await asyncio.to_thread(self.requeue,job.id,back=True)
                return False
            if payload.get("kind")=="sound":
                sent=True
                assets=await self.sound_assets(job,payload,provider)
                await asyncio.to_thread(self.finish,job.id,assets=assets,actual=0)
                return True
            speech=payload.get("kind")=="speech"
            if not personal and speech:
                from rpg_media.providers.piper_speech import PiperSpeechProvider
                from rpg_media.providers.speech import OpenAISpeechProvider
                direct = (payload["provider"], type(provider)) in (("piper-speech", PiperSpeechProvider), ("openai-speech", OpenAISpeechProvider),
                                                                   ("local-speech", LocalSpeechProvider))
                if not isinstance(provider, FakeSpeechProvider) and not direct:
                    await self.approved_speech_provider(payload["model"])
            if not personal and not speech and not isinstance(provider, (FakeImageProvider, LocalImageProvider, CloudflareImageProvider)):
                if payload["model"] not in getattr(self.providers, "image_models", ()) or not isinstance(provider, OpenRouterImageProvider):
                    raise JobError("model_not_approved")
            requests=([SpeechRequest.model_validate(segment) for segment in payload["segments"]] if speech
                      else [ImageRequest.model_validate(payload["image"])])
            segment_bounds=[0 if personal else self.limits.euros(provider.cost_upper_bound(request),"USD") for request in requests]
            current_bound=sum(segment_bounds)
            with Session(self.store.engine) as session:
                reserved=session.get(BudgetReservation,job.id).estimated_eur_micros
                reservations=session.exec(select(BudgetReservation)).all()
                committed=sum(r.actual_eur_micros if r.status=="settled" else r.estimated_eur_micros for r in reservations)
            if committed > self.limits.euros(self.limits.global_eur,"EUR"):
                raise JobError("budget_exceeded")
            if current_bound > reserved:
                raise JobError("budget_exceeded")
            reference_audio=await asyncio.to_thread(self.reference_audio,payload["reference"]) if payload.get("reference") else None
            entries=[]
            known_actual=0
            for index,request in enumerate(requests):
                if 'character_delegator' in payload:
                    await self.authorize_character_delegator(payload['character_delegator'], job.campaign_ref)
                await self.authorize(payload["identity"],job.campaign_ref)
                if personal:
                    profile, provider = await self.personal_provider(personal, payload['identity'], version=payload['personal_version'],
                        remaining_budget_usd=personal_reserved-known_actual)
                    if known_actual >= personal_reserved:
                        raise JobError('personal_budget_exceeded')
                if isinstance(provider, CloudflareImageProvider):
                    await asyncio.to_thread(self.reserve_neurons, provider, request)
                if personal or isinstance(provider, (OpenRouterImageProvider, OpenRouterSpeechProvider)):
                    async def check_before_send():
                        nonlocal sent, personal_actual
                        if 'character_delegator' in payload:
                            await self.authorize_character_delegator(payload['character_delegator'], job.campaign_ref)
                        if personal:
                            await self.personal_authorize(payload['identity'])
                        # Campaign membership is the final remote authorization read.
                        await self.authorize(payload['identity'], job.campaign_ref)
                        if personal:
                            with Session(self.store.engine) as session:
                                current_profile = session.get(PersonalModel, personal)
                                if not current_profile.active or current_profile.version != payload['personal_version']:
                                    raise JobError('personal_model_revoked')
                        sent=True
                        if personal:
                            personal_actual=None
                    async def before_send():
                        try:
                            await check_before_send()
                        except JobError as exc:
                            raise ProviderError(exc.code) from None
                    provider.before_send = before_send
                else:
                    sent=True
                actual=None
                if isinstance(provider, LocalSpeechProvider):
                    result=await self.measured(job,provider.generate(request,reference_audio=reference_audio))
                else:
                    result=await self.measured(job,provider.generate(request))
                if personal:
                    if result.cost_currency != 'USD' or result.cost_amount is None or not result.cost_amount.is_finite() or result.cost_amount < 0:
                        raise JobError('cost_unknown')
                    known_actual += result.cost_amount
                    personal_actual = known_actual
                    self.record_personal(job.id, known_actual)
                    actual = 0
                    if known_actual > personal_reserved:
                        raise JobError('personal_budget_exceeded')
                    segment_actual = 0
                else:
                    segment_actual=self.limits.euros(result.cost_amount,result.cost_currency)
                if not personal:
                    known_actual+=segment_actual
                    actual=known_actual
                if segment_actual > segment_bounds[index] or (not personal and actual > reserved) or result.provider!=provider.name or result.model!=provider.model:
                    raise JobError("provider_contract_violation")
                parameters={"provider_config_version":provider.config_version, "style":payload["style"],
                            "request":request.model_dump(mode="json")}
                if payload.get("art_direction"):
                    parameters["art_direction"] = payload["art_direction"]
                if personal:
                    parameters["payer"] = "personal"
                if payload.get("preparation"):
                    parameters["preparation"] = True
                if speech:
                    parameters.update(index=index,segment_count=len(requests),duration_seconds=validate_audio(result.content,result.mime))
                entries.append((result.content,dict(
                    type="voice" if speech else request.type, mime=result.mime, request_fingerprint=job.request_fingerprint,
                    owner_sub=job.owner_sub, campaign_ref=job.campaign_ref, universe_ref=payload["universe_ref"],
                    prompt=request.text if speech else request.prompt, provider=result.provider, model=result.model, lang=request.lang,
                    cost_amount=result.cost_amount, cost_currency=result.cost_currency, provenance=payload["provenance"],
                    generation_parameters=parameters)))
            assets=await asyncio.to_thread(self.store.create_many,entries)
            await asyncio.to_thread(self.finish,job.id,assets=assets,actual=actual,personal_actual=personal_actual)
        except asyncio.CancelledError:
            if job.request.get("kind") in BACKGROUND_KINDS:
                await asyncio.to_thread(self.requeue,job.id)  # gratuit et sans effet de bord : il reprendra
                raise
            # No automatic replay of an interrupted, possibly billable call.
            await asyncio.to_thread(self.finish,job.id,error="worker_interrupted",release=not sent,actual=actual,personal_actual=personal_actual)
            raise
        except (JobError,ProviderError) as exc:
            if exc.code == "daily_quota_exhausted" and isinstance(provider, CloudflareImageProvider) and sent:
                try:
                    await asyncio.to_thread(self.exhaust_neurons, provider)
                except Exception:
                    LOGGER.warning("cloudflare quota not recorded")  # le job doit quand même se terminer
            charge = getattr(exc, 'known_cost_usd', getattr(exc, 'cost_amount', None))
            final = getattr(exc, 'cost_is_final', True) and exc.code != 'cost_unknown'
            observation = getattr(exc, 'observed_cost_usd', charge if not final else None)
            if personal and not final:
                personal_actual = None
                actual = None
                if isinstance(observation, Decimal) and observation.is_finite() and observation >= 0:
                    self.record_personal(job.id, known_actual+observation, observed=True)
            elif personal and isinstance(charge, Decimal) and charge.is_finite() and charge >= 0:
                known_actual += charge
                personal_actual = known_actual
                actual = 0
                self.record_personal(job.id, known_actual)
            await asyncio.to_thread(self.finish,job.id,error=exc.code,release=not sent,actual=actual,personal_actual=personal_actual)
        except Exception:
            await asyncio.to_thread(self.finish,job.id,error="generation_failed",release=not sent,actual=actual,personal_actual=personal_actual)
        return True

    def neurons_left(self, provider):
        """Quota du jour moins les neurons réservés et ceux des portraits Cloudflare encore en file (réservés à leur
        exécution) : une rafale de soumissions ne part pas toute à Cloudflare quand le PC peut en prendre une partie."""
        with Session(self.store.engine) as session:
            row = session.get(CloudflareNeurons, utc_day())
            queued = session.exec(select(Job.request).where(Job.status == "queued")).all()
            waiting = sum(provider.neurons(ImageRequest.model_validate(request["image"])) for request in queued
                          if request.get("provider") == "cloudflare-image")
            return provider.daily_neurons - (row.neurons if row else 0) - waiting

    def reserve_neurons(self, provider, request):
        """Réserve le tarif du portrait sur le quota gratuit du jour, avant l'appel ; refus sans appel au-delà."""
        neurons = provider.neurons(request)
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = session.get(CloudflareNeurons, utc_day()) or CloudflareNeurons(day=utc_day())
            if row.neurons + neurons > provider.daily_neurons:
                raise JobError("daily_quota_exhausted")
            row.neurons += neurons
            session.add(row)
            session.commit()

    def exhaust_neurons(self, provider):
        """Cloudflare a refusé pour quota épuisé (autre usage du compte, tarif changé) : plus d'appel aujourd'hui."""
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = session.get(CloudflareNeurons, utc_day()) or CloudflareNeurons(day=utc_day())
            row.neurons = max(row.neurons, provider.daily_neurons)
            session.add(row)
            session.commit()

    async def measured(self, job, call):
        """Page santé : appel, échec et lenteur comptés par clé de fournisseur (sans le modèle), type et partie ;
        un modèle personnel reste `personal`, jamais l'identité du membre qui le fournit."""
        payload=job.request
        provider='personal' if payload.get('personal_model_id') else payload['provider'].split(':')[0]
        start=time.monotonic()
        failed=True
        try:
            result=await call
            failed=False
            return result
        finally:
            AI_PROVIDERS.call(provider,payload.get('kind'),job.campaign_ref,seconds=time.monotonic()-start,error=failed)

    async def sound_assets(self, job, payload, provider):
        """Bank sound (PS-4): the bank's source, license and attribution become the asset provenance; never generated."""
        request=SoundRequest.model_validate(payload["sound"])
        result=await self.measured(job,provider.find(request))
        duration=validate_audio(result.content,result.mime)
        parameters={"provider_config_version":provider.config_version,"request":request.model_dump(mode="json"),
                    "duration_seconds":duration,
                    "bank":{"name":result.provider,"source":result.source,"id":result.bank_id,"title":result.title,"url":result.url}}
        if payload.get("preparation"):
            parameters["preparation"]=True
        provenance={"source_ref":result.url or f"{result.provider}:{result.bank_id}","source":result.source,"license":result.license,
                    "attribution":{"en":result.attribution,"fr":result.attribution}}
        entry=(result.content,dict(type="music",mime=result.mime,request_fingerprint=job.request_fingerprint,
            owner_sub=job.owner_sub,campaign_ref=job.campaign_ref,universe_ref=payload["universe_ref"],prompt=request.query,
            provider=result.provider,model=result.model,lang=request.lang,title={"en":result.title,"fr":result.title},
            cost_amount=Decimal("0"),cost_currency="EUR",provenance=provenance,generation_parameters=parameters))
        return await asyncio.to_thread(self.store.create_many,[entry])

    async def music_assets(self, job, payload, provider):
        """Les versions d'une demande de musique (MG-6) ; None si le job doit attendre (report).

        Chaque version finie devient un asset tout de suite et reste acquise (`music_done` dans la demande) : avant chaque
        version, le job cède la place à un job voix, image ou son arrivé entre-temps (dernière priorité, MG-3), et sur le
        PC de calcul il attend qu'aucune partie ne soit en cours ; il repart en file et reprend à la version suivante.
        PC éteint : échec rapide, la bibliothèque libre reste la source."""
        request=MusicRequest.model_validate(payload["music"])
        local=isinstance(provider,LocalMusicProvider)
        done={index:ident for index,ident in payload.get("music_done",[])}
        for index,seed in enumerate(request.seeds()):
            if index in done:
                continue
            if await asyncio.to_thread(self.foreground_waiting):
                return None
            if local and not await self.game_activity.free():
                self.background_hold=time.monotonic()+MUSIC_HOLD_SECONDS
                return None
            await self.authorize(payload["identity"],job.campaign_ref)
            try:
                if local and not await provider.available():
                    raise ProviderError("provider_unavailable")
                result=await self.measured(job,provider.generate(request,seed=seed))
            except ProviderError as exc:
                if exc.code != "loop_not_found":
                    if sum(1 for ident in done.values() if ident) >= 2:
                        break  # deux versions déjà faites : on les propose plutôt que d'échouer
                    raise
                done[index]=None  # même après une seconde graine : la version manque, les autres restent proposées
                await asyncio.to_thread(self.record_music,job.id,done)
                continue
            if result.provider!=provider.name or result.model!=provider.model or result.cost_amount!=0:
                raise JobError("provider_contract_violation")
            duration=validate_audio(result.content,result.mime)
            title=f"{request.description} — version {index+1}"
            parameters={"provider_config_version":provider.config_version,"request":request.model_dump(mode="json"),
                        "preparation":True,"review":"to_review","version":index+1,"version_count":request.versions,
                        "seed":result.seed,"scene_ref":request.scene_ref,"style":request.style,
                        "duration_seconds":duration,"loop":result.loop}
            if request.song:  # paroles validées et leur langue, gardées avec chaque version (§9, MG-13)
                parameters["song"]=request.song.model_dump(mode="json")
            provenance={**payload["provenance"],"source":provider.source,"license":provider.license}
            entry=(result.content,dict(type="music",mime=result.mime,request_fingerprint=job.request_fingerprint,
                owner_sub=job.owner_sub,campaign_ref=job.campaign_ref,universe_ref=payload["universe_ref"],
                prompt=request.description,provider=result.provider,model=result.model,lang=request.lang,
                title={"en":title,"fr":title},cost_amount=Decimal("0"),cost_currency="EUR",provenance=provenance,
                generation_parameters=parameters))
            done[index]=(await asyncio.to_thread(self.store.create_many,[entry]))[0].id
            await asyncio.to_thread(self.record_music,job.id,done)
        idents=[done[index] for index in sorted(done) if done[index]]
        if len(idents) < 2:
            raise ProviderError("loop_not_found")
        with Session(self.store.engine) as session:
            return [session.get(Asset,ident) for ident in idents]

    def animation_sources(self, request, principal, universe_ref):
        """Le portrait et l'audio de la réplique : assets de préparation du même univers, lisibles par le demandeur. Leur
        contenu entre dans l'empreinte : un portrait ou une réplique refaits donnent une nouvelle animation."""
        portrait = self.store.get(request.portrait_asset_id, principal)
        voice = self.store.get(request.voice_asset_id, principal)
        # Toute image de préparation, comme pour le jeton détouré : un portrait envoyé par le créateur est rangé « scene ».
        if (portrait is None or not portrait.mime.startswith("image/")
                or voice is None or voice.type != "voice" or not voice.mime.startswith("audio/")
                or any(asset.campaign_ref is not None or asset.universe_ref != universe_ref for asset in (portrait, voice))):
            raise JobError("reference_not_found")
        seconds = validate_audio(self.store.blob_path(voice).read_bytes(), voice.mime)
        if seconds > ANIMATION_MAX_SECONDS:
            raise JobError("animation_too_long")
        return {"portrait": {"asset_id": portrait.id, "sha256": portrait.content_sha256},
                "voice": {"asset_id": voice.id, "sha256": voice.content_sha256, "seconds": round(seconds, 3)}}

    async def animation_assets(self, job, payload, provider):
        """Le portrait qui parle pendant la réplique (ID-14) ; None si le job doit attendre : une voix, une image ou un
        son en file, une partie en cours ou le PC de calcul éteint. C'est un travail de nuit : il attend, sans échouer."""
        if await asyncio.to_thread(self.foreground_waiting):
            return None
        if isinstance(provider,LocalGpu) and (not await self.game_activity.free() or not await provider.available()):
            self.background_hold=time.monotonic()+MUSIC_HOLD_SECONDS
            return None
        await self.authorize(payload["identity"],job.campaign_ref)
        sources=payload["animation"]
        portrait=self.reference_image(sources["portrait"])
        seconds=sources["voice"]["seconds"]
        result=await self.measured(job,provider.generate(portrait,seconds))
        if result.provider!=provider.name or result.model!=provider.model:
            raise JobError("provider_contract_violation")
        validate_video(result.content,result.mime)
        parameters={"provider_config_version":provider.config_version,"preparation":True,"duration_seconds":seconds,
                    "animation_of":{"portrait":"media:"+sources["portrait"]["asset_id"],
                                    "voice":"media:"+sources["voice"]["asset_id"]}}
        provenance={**payload["provenance"],"source":provider.source,"license":provider.license}
        entry=(result.content,dict(type="animation",mime=result.mime,request_fingerprint=job.request_fingerprint,
            owner_sub=job.owner_sub,campaign_ref=None,universe_ref=payload["universe_ref"],prompt="",
            provider=result.provider,model=result.model,lang="fr",cost_amount=Decimal("0"),cost_currency="EUR",
            provenance=provenance,generation_parameters=parameters))
        return await asyncio.to_thread(self.store.create_many,[entry])

    def reference_image(self, reference):
        with Session(self.store.engine) as session:
            asset = session.get(Asset, reference['asset_id'])
        if asset is None or asset.content_sha256 != reference['sha256']:
            raise JobError('reference_not_found')
        return self.store.blob_path(asset).read_bytes()

    def foreground_waiting(self):
        """Un job voix, image ou son attend : la musique lui cède la carte entre deux versions."""
        with Session(self.store.engine) as session:
            return session.exec(select(Job.id).where(Job.status=="queued",Job.priority>=0)).first() is not None

    def record_music(self, ident, done):
        with Session(self.store.engine) as session:
            job=session.get(Job,ident)
            job.request={**job.request,"music_done":[[index,done[index]] for index in sorted(done)]}
            session.add(job)
            session.commit()

    def recover(self):
        with Session(self.store.engine) as session:
            for job in session.exec(select(Job).where(Job.status=="running")).all():
                if (job.request or {}).get("kind") in BACKGROUND_KINDS:
                    job.status="queued"  # musique, animation : rien de facturable ; la musique garde ses versions faites
                else:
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
