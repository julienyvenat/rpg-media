from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import Column, JSON
from sqlmodel import Field, SQLModel


class Asset(SQLModel, table=True):
    id: str = Field(default_factory=lambda: "asset/" + str(uuid4()), primary_key=True)
    type: str
    mime: str
    size_bytes: int
    content_sha256: str = Field(index=True)
    request_fingerprint: str = Field(index=True)
    universe_ref: str | None = None
    campaign_ref: str | None = Field(default=None, index=True)
    owner_sub: str = Field(index=True)
    title: dict = Field(default_factory=lambda: {"en":None, "fr":None}, sa_column=Column(JSON))
    prompt: str = ""
    provider: str
    model: str = ""
    lang: str = "en"
    cost_amount: Decimal = Field(default=Decimal("0"), max_digits=18, decimal_places=6)
    cost_currency: str = "EUR"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    provenance: dict = Field(default_factory=dict, sa_column=Column(JSON))
    revealed: bool = False
    visibility_version: int = 1
    generation_parameters: dict = Field(default_factory=dict, sa_column=Column(JSON))


class Job(SQLModel, table=True):
    id: str = Field(default_factory=lambda: "job/" + str(uuid4()), primary_key=True)
    status: str = Field(default="queued", index=True)
    request_fingerprint: str = Field(index=True)
    owner_sub: str = Field(index=True)
    campaign_ref: str | None = Field(default=None, index=True)
    request: dict = Field(sa_column=Column(JSON))
    asset_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    error_code: str | None = None
    # CDC Accès rapide aux tables, lot 5 : 1 = génération anticipée, servie avant les jobs ordinaires (0).
    priority: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BudgetReservation(SQLModel, table=True):
    job_id: str = Field(primary_key=True, foreign_key="job.id")
    estimated_eur_micros: int
    actual_eur_micros: int | None = None
    status: str = "reserved"


class CampaignMediaPolicy(SQLModel, table=True):
    campaign_ref: str = Field(primary_key=True)
    responsible_sub: str | None = None
    image_model: str | None = None

    speech_model: str | None = None


class VisibilityReceipt(SQLModel, table=True):
    actor_sub: str = Field(primary_key=True)
    operation_id: str = Field(primary_key=True)
    asset_id: str
    request: dict = Field(sa_column=Column(JSON, nullable=False))
    result: dict = Field(sa_column=Column(JSON, nullable=False))


class LiveSpeechSpend(SQLModel, table=True):
    """Upper-bound reservation of one paid live synthesis (no asset, no job); the text itself is never stored."""
    id: str = Field(default_factory=lambda: "live-speech/" + str(uuid4()), primary_key=True)
    provider: str
    campaign_ref: str = Field(index=True)
    owner_sub: str
    characters: int
    estimated_eur_micros: int
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CloudflareNeurons(SQLModel, table=True):  # type: ignore[call-arg]  # fausse alerte connue de SQLModel
    """Neurons Workers AI réservés par jour UTC (YVE-495) : chaque portrait Cloudflare réserve son tarif avant l'appel,
    sous le quota gratuit du jour ; un refus de Cloudflare pour quota épuisé porte le jour à ce quota."""
    day: str = Field(primary_key=True)
    neurons: int = 0


class SessionRecording(SQLModel, table=True):  # type: ignore[call-arg]
    """Transcription de la séance après coup (CDC Saisie vocale, lot 5, SV-12 à SV-15) : une séance enregistrée avec
    l'accord de tous ses joueurs ; seul le texte reste une fois transcrit, rattaché à la campagne, pour le MJ seul."""
    id: str = Field(default_factory=lambda: "recording/" + str(uuid4()), primary_key=True)
    campaign_ref: str = Field(index=True)
    session_ref: str = Field(index=True, unique=True)
    lang: str = "fr"
    vocabulary: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    status: str = Field(default="recording", index=True)  # recording, pending, running, done, failed
    error_code: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: datetime | None = None
    transcribed_at: datetime | None = None
    transcript: dict | None = Field(default=None, sa_column=Column(JSON))


class RecordingSegment(SQLModel, table=True):  # type: ignore[call-arg]
    """Un morceau d'audio d'un micro de la séance ; son fichier est effacé dès la transcription faite (SV-14)."""
    id: int | None = Field(default=None, primary_key=True)
    recording_id: str = Field(index=True)
    speaker_sub: str
    speaker: str
    started_at: datetime
    size_bytes: int
