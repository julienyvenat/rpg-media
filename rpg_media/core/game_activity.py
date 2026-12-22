"""Partie en cours ? (CDC Musique générée en local, MG-3 : jamais de génération de musique pendant une partie.)

Le hub donne ses séances `running` dans `GET /healthz` avec l'en-tête `X-Sante-Token` (page santé, lot 4), avec la
dernière présence d'un participant (`last_seen`). Une séance compte comme une partie en cours si quelqu'un y était
présent dans l'heure (`MEDIA_MUSIC_GAME_IDLE_MINUTES`) : une séance de démo jamais close ne bloque pas la musique pour
toujours. Hub injoignable, réponse illisible, jeton ou adresse absents, ou hub d'avant `last_seen` : la carte est
réputée occupée par une partie (la musique attend, rien ne bloque ailleurs).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import time

import httpx

from .observability import LOGGER

MISSING = object()


class GameActivity:
    def __init__(self, url: str | None, token: str | None, *, idle_minutes: float = 60, ttl: float = 30,
                 transport=None):
        self.url, self.token, self.transport = url or None, token or None, transport
        self.idle, self.ttl = timedelta(minutes=idle_minutes), ttl
        self.checked: tuple[float, bool] | None = None

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("MEDIA_GAME_ACTIVITY_URL"), os.environ.get("RPG_SANTE_TOKEN"),
                   idle_minutes=float(os.environ.get("MEDIA_MUSIC_GAME_IDLE_MINUTES", "60")))

    async def free(self) -> bool:
        """Vrai si aucune partie n'est en cours ; lu au plus une fois toutes les `ttl` secondes."""
        now = time.monotonic()
        if self.checked is None or now - self.checked[0] >= self.ttl:
            self.checked = (now, await self.read())
        return self.checked[1]

    async def read(self) -> bool:
        if self.url is None or self.token is None:
            LOGGER.warning("music deferred: game activity not configured", extra={"event": "music_deferred"})
            return False
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=5.0, follow_redirects=False,
                                         trust_env=False) as client:
                response = await client.get(self.url, headers={"X-Sante-Token": self.token})
            sessions = response.json()["metrics"]["sessions"] if response.status_code == 200 else None
            if not isinstance(sessions, list):
                raise ValueError
            limit = datetime.now(timezone.utc) - self.idle
            for session in sessions:
                seen = session.get("last_seen", MISSING)
                if seen is MISSING:
                    return False  # hub d'avant last_seen : toute séance running compte
                if seen is not None and datetime.fromisoformat(seen.replace("Z", "+00:00")) >= limit:
                    return False
            return True
        except Exception:
            LOGGER.warning("music deferred: hub activity unreadable", extra={"event": "music_deferred"})
            return False
