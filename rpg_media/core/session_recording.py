"""Transcription de la séance après coup (CDC Saisie vocale avec Whisper, lot 5, SV-12 à SV-15 ; Mémoire de campagne,
MC-21).

La table ouvre l'enregistrement d'une séance une fois l'accord de tous ses joueurs obtenu (SV-13), relaie l'audio de
chaque micro par morceaux, puis le ferme en fin de séance ; un refus l'efface tout entier. La transcription tourne la
nuit : jamais pendant une partie, derrière tout job en attente et derrière le direct sur la carte (SV-15). Chaque ligne
dit qui parle, d'après le micro qui l'a captée (SV-12). L'audio est effacé dès la transcription faite, ou dès qu'elle
échoue : seul le texte reste, rattaché à la campagne et lisible du MJ seul (SV-14). Contrat :
docs/session-transcription.md."""
from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from rpg_media.providers.images import ProviderError
from .jobs import JobError
from .models import RecordingSegment, SessionRecording
from .observability import LOGGER
from .transcription import recording as is_recording

MAX_SEGMENT_BYTES = 2 * 1024 * 1024
MAX_SEGMENTS = 2000  # ~11 h de séance pour 3 micros à un morceau par minute
HOLD_SECONDS = 60.0
STALLED = timedelta(hours=1)  # transcription « running » sans progrès : elle repart  # partie en cours, job en attente ou PC éteint : on réessaie dans une minute
SESSION_REF = r"^[A-Za-z0-9_:/.-]{1,200}$"


class RecordingOpen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_ref: str = Field(pattern=r"^campaign/[A-Za-z0-9_-]{1,191}$")
    session_ref: str = Field(pattern=SESSION_REF)
    lang: Literal["fr", "en"] = "fr"
    # Noms propres de la séance pour l'invite de Whisper (SV-8) ; le texte n'est lu que par le MJ.
    vocabulary: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=100)


class SegmentUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    speaker_sub: str = Field(min_length=1, max_length=200)
    speaker: str = Field(min_length=1, max_length=120)  # ce que lira le MJ : « Alice (Brann) », « Salon »
    started_at: datetime
    audio: str = Field(min_length=4, max_length=4 * MAX_SEGMENT_BYTES)


def aware(moment: datetime) -> datetime:
    """SQLite rend des dates sans fuseau : elles sont en UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class SessionRecordings:
    def __init__(self, queue, transcriber, directory: Path, *, idle_hours=None, clock=time.monotonic):
        self.queue, self.transcriber, self.directory, self.clock = queue, transcriber, Path(directory), clock
        self.engine = queue.store.engine
        self.idle = timedelta(hours=idle_hours if idle_hours is not None
                              else float(os.environ.get("MEDIA_RECORDING_IDLE_HOURS", "6")))
        # Au-delà, l'audio d'une séance jamais transcrite (PC absent, modèle en échec) est effacé sans texte.
        self.keep = timedelta(days=float(os.environ.get("MEDIA_RECORDING_KEEP_DAYS", "7")))
        self.hold = 0.0
        self.task: asyncio.Task | None = None
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    # --- Droits ------------------------------------------------------------------------------------------------

    async def table(self, principal, campaign_ref):
        """Écritures : la table seule, MJ de la campagne (identité de service), comme la saisie vocale."""
        await self.queue.authorize(principal, campaign_ref, submitting=True)
        if principal.get("sub") != "service/table":
            raise JobError("forbidden")

    async def gm(self, principal, campaign_ref):
        """Lectures : le MJ de la campagne seul (humain, table ou MJ IA), relu dans le hub ; un joueur n'y a jamais accès."""
        if "media:read" not in principal.get("scope", []):
            raise JobError("forbidden")
        if await self.queue.authorize(principal, campaign_ref) != "gm":
            raise JobError("forbidden")

    async def speaker_member(self, sub, campaign_ref):
        try:
            role = await self.queue.membership({"sub": sub}, campaign_ref)
        except JobError:
            raise
        except Exception:
            raise JobError("hub_unavailable") from None
        if role not in ("gm", "player"):
            raise JobError("forbidden")

    def find(self, ident) -> SessionRecording | None:
        with Session(self.engine) as session:
            return session.get(SessionRecording, "recording/" + str(ident))

    # --- Table -------------------------------------------------------------------------------------------------

    async def open(self, body: RecordingOpen, principal) -> tuple[SessionRecording, bool]:
        await self.table(principal, body.campaign_ref)
        vocabulary = list(dict.fromkeys(name.strip() for name in body.vocabulary if name.strip()))
        return await asyncio.to_thread(self.opened, body, vocabulary)

    def opened(self, body, vocabulary) -> tuple[SessionRecording, bool]:
        # Une table qui réessaie ouvre deux fois la même séance : une seule ligne, la seconde la retrouve.
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            existing = session.exec(select(SessionRecording).where(
                SessionRecording.session_ref == body.session_ref)).first()
            if existing is not None:
                if existing.campaign_ref != body.campaign_ref or existing.status != "recording":
                    raise JobError("recording_closed")
                return existing, False
            created = SessionRecording(campaign_ref=body.campaign_ref, session_ref=body.session_ref, lang=body.lang,
                                       vocabulary=vocabulary)
            session.add(created)
            session.commit()
            session.refresh(created)
            return created, True

    async def owned(self, ident, principal, *, write=True) -> SessionRecording:
        found = self.find(ident)
        if found is None:
            raise JobError("recording_not_found")
        await (self.table(principal, found.campaign_ref) if write else self.gm(principal, found.campaign_ref))
        return found

    async def add(self, ident, body: SegmentUpload, principal):
        found = await self.owned(ident, principal)
        if found.status != "recording":
            raise JobError("recording_closed")
        await self.speaker_member(body.speaker_sub, found.campaign_ref)
        try:
            audio = base64.b64decode(body.audio, validate=True)
        except (binascii.Error, ValueError):
            raise JobError("audio_invalid") from None
        if len(audio) > MAX_SEGMENT_BYTES:
            raise JobError("audio_too_large")
        if not is_recording(audio):
            raise JobError("audio_invalid")
        # Hors de la boucle : un morceau par minute et par micro toute la séance, à côté du direct.
        await asyncio.to_thread(self.store_segment, found, body, audio)

    def store_segment(self, found, body, audio):
        now = datetime.now(timezone.utc)
        # L'horloge du téléphone sert à ordonner les voix ; jamais dans le futur ni avant l'ouverture.
        started = min(max(aware(body.started_at), aware(found.created_at)), now)
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current = session.get(SessionRecording, found.id)
            if current is None or current.status != "recording":
                raise JobError("recording_closed")
            if len(session.exec(select(RecordingSegment.id).where(RecordingSegment.recording_id == found.id)).all()) >= MAX_SEGMENTS:
                raise JobError("recording_too_long")
            segment = RecordingSegment(recording_id=found.id, speaker_sub=body.speaker_sub, speaker=body.speaker.strip(),
                                       started_at=started, size_bytes=len(audio))
            session.add(segment)
            session.flush()
            folder = self.folder(found.id)
            folder.mkdir(exist_ok=True, mode=0o700)
            path = folder / str(segment.id)
            try:
                path.write_bytes(audio)
                path.chmod(0o600)
                current.updated_at = now
                session.add(current)
                session.commit()
            except BaseException:
                path.unlink(missing_ok=True)  # pas de fichier sans sa ligne
                raise

    async def close(self, ident, principal) -> SessionRecording:
        found = await self.owned(ident, principal)
        return await asyncio.to_thread(self.mark_closed, found.id)

    def mark_closed(self, ident) -> SessionRecording:
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            found = session.get(SessionRecording, ident)
            if found.status == "recording":
                found.status = "pending"
                found.closed_at = found.updated_at = datetime.now(timezone.utc)
                session.add(found)
                session.commit()
                session.refresh(found)
            return found

    async def delete(self, ident, principal):
        """SV-13 : un joueur refuse en cours de route ; tout ce qui a été enregistré est effacé, texte compris."""
        found = await self.owned(ident, principal)
        await asyncio.to_thread(self.forget, found.id)

    def forget(self, ident):
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            for segment in session.exec(select(RecordingSegment).where(RecordingSegment.recording_id == ident)).all():
                session.delete(segment)
            current = session.get(SessionRecording, ident)
            if current is not None:
                session.delete(current)
            session.commit()
        self.erase(ident)

    # --- Lecture par le MJ -------------------------------------------------------------------------------------

    async def listing(self, campaign_ref, principal) -> list[SessionRecording]:
        await self.gm(principal, campaign_ref)
        with Session(self.engine) as session:
            return list(session.exec(select(SessionRecording).where(SessionRecording.campaign_ref == campaign_ref)
                                     .order_by(SessionRecording.created_at.desc())).all())  # type: ignore[attr-defined]

    # --- Audio ---------------------------------------------------------------------------------------------------

    def folder(self, ident) -> Path:
        return self.directory / ident.removeprefix("recording/")

    def erase(self, ident):
        shutil.rmtree(self.folder(ident), ignore_errors=True)

    # --- Transcription de nuit -----------------------------------------------------------------------------------

    def recover(self):
        """Au démarrage : une transcription interrompue repart (l'audio qui reste est encore là) ; un dossier d'audio sans
        enregistrement en cours (effacé ou terminé juste avant un arrêt brutal) est effacé."""
        with Session(self.engine) as session:
            for found in session.exec(select(SessionRecording).where(SessionRecording.status == "running")).all():
                found.status = "pending"
                session.add(found)
            session.commit()
            live = {found.id.removeprefix("recording/") for found in session.exec(select(SessionRecording).where(
                SessionRecording.status.in_(("recording", "pending", "running")))).all()}  # type: ignore[attr-defined]
        for folder in self.directory.iterdir():
            if folder.name not in live:
                shutil.rmtree(folder, ignore_errors=True)

    def close_idle(self):
        """Une séance jamais fermée (table redémarrée, onglet perdu) part en transcription après `idle` sans audio ; une
        transcription bloquée sans progrès depuis une heure repart ; une séance qui attend depuis plus de `keep` perd son
        audio : il ne reste jamais indéfiniment sur le disque."""
        now = datetime.now(timezone.utc)
        expired = []
        with Session(self.engine) as session:
            for found in session.exec(select(SessionRecording).where(
                    SessionRecording.status.in_(("recording", "pending", "running")))).all():  # type: ignore[attr-defined]
                if aware(found.created_at) <= now - self.keep:
                    expired.append(found.id)
                elif found.status == "recording" and aware(found.updated_at) <= now - self.idle:
                    found.status, found.closed_at = "pending", now
                    session.add(found)
                elif found.status == "running" and aware(found.updated_at) <= now - STALLED:
                    found.status = "pending"
                    session.add(found)
            session.commit()
        for ident in expired:
            self.finish(ident, "transcription_expired")

    def next_pending(self) -> SessionRecording | None:
        with Session(self.engine) as session:
            return session.exec(select(SessionRecording).where(SessionRecording.status == "pending")
                                 .order_by(SessionRecording.closed_at, SessionRecording.id)).first()  # type: ignore[arg-type]

    async def ready(self) -> bool:
        """SV-15 : après le direct et toute autre demande, la nuit. Les jobs en file passent d'abord ; avec le PC de
        calcul, jamais pendant une partie ni PC éteint."""
        if await asyncio.to_thread(self.queue.foreground_waiting):
            return False
        if getattr(self.transcriber, "night_only", False):
            return await self.queue.game_activity.free() and await self.transcriber.available()
        return True

    async def run_one(self) -> bool:
        await asyncio.to_thread(self.close_idle)
        if self.transcriber is None or self.clock() < self.hold:
            return False
        found = await asyncio.to_thread(self.next_pending)
        if found is None:
            return False
        if not await self.ready():
            self.hold = self.clock() + HOLD_SECONDS
            return False
        await asyncio.to_thread(self.set_status, found.id, "running")
        try:
            done = await self.transcribe(found)
        except ProviderError as error:
            if error.code not in ("transcription_saturated", "transcription_unavailable"):
                raise
            # PC parti ou occupé : on reprendra plus tard, là où on en était ; l'audio qui reste attend encore.
            await asyncio.to_thread(self.set_status, found.id, "pending")
            self.hold = self.clock() + HOLD_SECONDS
            return False
        except Exception:
            LOGGER.exception("Session transcription failed", extra={"event": "session_transcription_failed",
                                                                    "campaign": found.campaign_ref})
            await asyncio.to_thread(self.set_status, found.id, "pending")  # jamais coincée « running » avec son audio
            self.hold = self.clock() + HOLD_SECONDS
            return False
        if done:
            lines = await asyncio.to_thread(self.finish, found.id, None)
            LOGGER.info("Session transcribed", extra={"event": "session_transcribed", "campaign": found.campaign_ref,
                                                      "lines": lines})
        return True

    def set_status(self, ident, status):
        with Session(self.engine) as session:
            found = session.get(SessionRecording, ident)
            if found is not None:  # effacé entre-temps (refus)
                found.status, found.updated_at = status, datetime.now(timezone.utc)
                session.add(found)
                session.commit()

    def segments(self, ident) -> list[RecordingSegment]:
        with Session(self.engine) as session:
            return list(session.exec(select(RecordingSegment).where(RecordingSegment.recording_id == ident)
                                     .order_by(RecordingSegment.started_at, RecordingSegment.id)).all())  # type: ignore[arg-type]

    async def transcribe(self, found: SessionRecording) -> bool:
        """Morceau par morceau : chaque morceau transcrit range ses lignes et perd aussitôt son audio ; une reprise
        repart du suivant. Un morceau illisible est sauté ; un morceau que le modèle n'arrive pas à transcrire aussi,
        mais seulement si le modèle a marché sur un autre pendant la passe : un PC en panne sur tout (aucun succès)
        laisse la séance en attente, audio compris. Faux si l'enregistrement a été effacé entre-temps."""
        # Une passe précédente a déjà réussi un morceau : le modèle marche, ses échecs sont propres à ces morceaux.
        worked, failed = bool((found.transcript or {}).get("provider")), []
        for segment in await asyncio.to_thread(self.segments, found.id):
            audio = await asyncio.to_thread((self.folder(found.id) / str(segment.id)).read_bytes)
            lines = []
            try:
                result = await self.transcriber.transcribe_session(audio, found.lang, found.vocabulary)
            except ProviderError as error:
                if error.code == "transcription_failed":
                    failed.append(segment.id)  # décidé en fin de passe, selon que le modèle marche sur les autres
                    continue
                if error.code not in ("audio_invalid", "audio_too_long", "audio_too_large"):
                    raise
                result = None
            del audio
            if result is not None:
                worked = True
                start = aware(segment.started_at)
                lines = [{"at": (start + timedelta(seconds=part.start)).isoformat(), "speaker_sub": segment.speaker_sub,
                          "speaker": segment.speaker + (f" — voix {part.voice}" if part.voice else ""), "text": part.text}
                         for part in result.parts if part.text]
            if not await asyncio.to_thread(self.save_piece, found, segment.id, lines, result):
                return False
        if failed and not worked:
            raise ProviderError("transcription_unavailable")
        for segment_id in failed:  # le modèle marche : ces morceaux-là sont sautés
            if not await asyncio.to_thread(self.save_piece, found, segment_id, [], None):
                return False
        return True

    def save_piece(self, found, segment_id, lines, result) -> bool:
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current = session.get(SessionRecording, found.id)
            segment = session.get(RecordingSegment, segment_id)
            if current is None:
                return False
            transcript = dict(current.transcript or {"lang": found.lang, "provider": None, "model": None, "lines": []})
            if result is not None:
                transcript.update(provider=result.provider, model=result.model)
            transcript["lines"] = [*transcript["lines"], *lines]
            current.transcript, current.updated_at = transcript, datetime.now(timezone.utc)
            session.add(current)
            if segment is not None:
                session.delete(segment)
            session.commit()
        (self.folder(found.id) / str(segment_id)).unlink(missing_ok=True)  # SV-14 : effacé dès sa transcription
        return True

    def finish(self, ident, error) -> int:
        """SV-14 : terminé, l'audio est effacé ; en cas d'échec ou d'expiration aussi, sans texte : rien ne traîne."""
        lines = 0
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            for segment in session.exec(select(RecordingSegment).where(RecordingSegment.recording_id == ident)).all():
                session.delete(segment)
            found = session.get(SessionRecording, ident)
            if found is not None:
                now = datetime.now(timezone.utc)
                partial = bool((found.transcript or {}).get("lines"))
                # Expirée en cours de route : le texte déjà fait reste (« done », avec la raison), seul l'audio part.
                found.status, found.error_code, found.updated_at = ("failed" if error and not partial else "done"), error, now
                if error and not partial:
                    found.transcript, found.transcribed_at = None, None
                else:
                    transcript = dict(found.transcript or {"lang": found.lang, "provider": None, "model": None, "lines": []})
                    transcript["lines"] = sorted(transcript["lines"], key=lambda line: line["at"])
                    found.transcript, found.transcribed_at, lines = transcript, now, len(transcript["lines"])
                session.add(found)
            session.commit()
        self.erase(ident)
        return lines

    async def loop(self):
        while True:
            try:
                worked = await self.run_one()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Session transcription loop failed", extra={"event": "session_transcription_loop"})
                worked = False
            if not worked:
                await asyncio.sleep(5)

    async def start(self):
        await asyncio.to_thread(self.recover)
        self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
            self.task = None


def view(found: SessionRecording, *, transcript=False) -> dict:
    body: dict = {"recording_id": found.id.removeprefix("recording/"), "campaign_ref": found.campaign_ref,
            "session_ref": found.session_ref, "lang": found.lang, "status": found.status,
            "error_code": found.error_code, "created_at": aware(found.created_at).isoformat(),
            "closed_at": aware(found.closed_at).isoformat() if found.closed_at else None,
            "transcribed_at": aware(found.transcribed_at).isoformat() if found.transcribed_at else None}
    if transcript:
        body["transcript"] = found.transcript if found.status == "done" else None
    return body
