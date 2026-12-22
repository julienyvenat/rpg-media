"""Page santé, lot 1 : contrôles des dépendances et mesures de /healthz (rpg-platform `docs/conventions-inter-services.md`,
« Point de santé enrichi et collecte »). Jamais une clé, un montant, un nom ni un texte saisi.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import os
import shutil
import threading
import time

from sqlalchemy import or_, text
from sqlmodel import Session, select

from rpg_media.providers.local_gpu import LocalGpu
from .models import Job
from .observability import utc_iso

KINDS = ("image", "speech", "sound", "music")
# Un appel de plus de 20 s compte comme lent (SA-11).
SLOW_SECONDS = 20.0


class ProviderStats:
    """Compteurs par (fournisseur, type de média, partie) depuis le démarrage, au plus `limit` lignes : la ligne mise à
    jour le moins récemment sort la première."""

    def __init__(self, limit=200):
        self.limit, self.rows, self.lock = limit, OrderedDict(), threading.Lock()

    def _row(self, provider, kind, session_id):
        key = (provider, kind, session_id)
        row = self.rows.pop(key, None) or {"provider": provider, "kind": kind, "session_id": session_id,
                                           "calls": 0, "errors": 0, "slow": 0, "relays": 0, "last_error_at": None}
        self.rows[key] = row
        while len(self.rows) > self.limit:
            self.rows.popitem(last=False)
        return row

    def call(self, provider, kind, session_id, *, seconds, error=False):
        with self.lock:
            row = self._row(provider, kind, session_id)
            row["calls"] += 1
            row["slow"] += seconds > SLOW_SECONDS
            if error:
                row["errors"] += 1
                row["last_error_at"] = utc_iso(datetime.now(timezone.utc))

    def relay(self, provider, kind, session_id):
        """Le fournisseur n'a pas pu servir : la demande passe au suivant (compté sur celui qui a échoué)."""
        with self.lock:
            self._row(provider, kind, session_id)["relays"] += 1

    def snapshot(self):
        with self.lock:
            return [dict(row) for row in self.rows.values()]


AI_PROVIDERS = ProviderStats()


class Health:
    """Dépendances gardées 10 s (un appel répété ne touche pas la base) ; l'état du serveur GPU est gardé 30 s."""

    def __init__(self, store, providers, *, ttl=10.0, gpu_ttl=30.0, gpu_timeout=2.0):
        self.store, self.ttl, self.gpu_ttl, self.gpu_timeout = store, ttl, gpu_ttl, gpu_timeout
        self.gpu = next((p for p in (providers.get("local-speech"), providers.get("local-image")) if isinstance(p, LocalGpu)), None)
        self.cached, self.gpu_cached = None, None  # (instant monotone, valeur)
        self.lock = asyncio.Lock()

    def database(self):
        start = time.perf_counter()
        try:
            with self.store.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            status = "ok"
        except Exception:
            status = "down"
        return {"status": status, "latency_ms": round((time.perf_counter() - start) * 1000)}

    def storage(self):
        start = time.perf_counter()
        path = self.store.settings.data_dir
        try:
            if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
                status = "down"
            else:
                usage = shutil.disk_usage(path)
                status = "degraded" if usage.free < usage.total * 0.05 else "ok"
        except OSError:
            status = "down"
        return {"status": status, "latency_ms": round((time.perf_counter() - start) * 1000)}

    async def gpu_health(self):
        """`/health` du serveur GPU (délai court), ou None s'il ne répond pas ; la latence mesurée en millisecondes."""
        now = time.monotonic()
        if self.gpu_cached is not None and now - self.gpu_cached[0] < self.gpu_ttl:
            return self.gpu_cached[1]
        start = time.perf_counter()
        body = await self.gpu.health(self.gpu_timeout)
        self.gpu_cached = (time.monotonic(), (body, round((time.perf_counter() - start) * 1000)))
        return self.gpu_cached[1]

    async def dependencies(self):
        async with self.lock:
            if self.cached is not None and time.monotonic() - self.cached[0] < self.ttl:
                return self.cached[1]
            result = {"database": await asyncio.to_thread(self.database), "storage": await asyncio.to_thread(self.storage)}
            if self.gpu is not None:
                # Serveur GPU injoignable : les autres fournisseurs prennent le relais, le service reste utilisable.
                body, latency = await self.gpu_health()
                result["gpu"] = {"status": "ok" if body is not None else "degraded", "latency_ms": latency}
            self.cached = (time.monotonic(), result)
            return result

    def jobs(self):
        """Seulement les tâches actives et les échecs de la dernière heure ; le type vient de `request["kind"]`."""
        counts = {name: dict.fromkeys(KINDS, 0) for name in ("queued", "running", "failed_last_hour")}
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        with Session(self.store.engine) as session:
            rows = session.exec(select(Job.status, Job.request).where(or_(
                Job.status.in_(("queued", "running")), (Job.status == "failed") & (Job.updated_at >= since)))).all()
        for status, request in rows:
            kind = (request or {}).get("kind")
            if kind in KINDS:
                counts["failed_last_hour" if status == "failed" else status][kind] += 1
        return counts

    def disk(self):
        try:
            usage = shutil.disk_usage(self.store.settings.data_dir)
            return {"free_bytes": usage.free, "total_bytes": usage.total}
        except OSError:
            return {"free_bytes": None, "total_bytes": None}

    async def metrics(self):
        gpu = {"configured": self.gpu is not None, "reachable": None, "busy": None,
               "memory_used_bytes": None, "memory_total_bytes": None}
        if self.gpu is not None:
            body, _ = await self.gpu_health()
            gpu["reachable"] = body is not None
            if body is not None:
                for key in ("busy", "memory_used_bytes", "memory_total_bytes"):
                    value = body.get(key)
                    valid = isinstance(value, bool) if key == "busy" else isinstance(value, int) and not isinstance(value, bool)
                    gpu[key] = value if valid else None
        return {"storage": await asyncio.to_thread(self.disk), "jobs": await asyncio.to_thread(self.jobs), "gpu": gpu,
                "ai_providers": AI_PROVIDERS.snapshot()}
