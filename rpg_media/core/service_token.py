"""Jetons de service media -> hub, obtenus avec un secret machine lu dans un fichier privé.

Reproduit l'échange backend de table : ``POST /api/v1/auth/service-token`` avec
``{service, secret, audience, scopes}``. Le jeton (TTL hub <= 300 s) est mis en cache jusqu'à ~30 s avant son
expiration ; une seule émission concurrente ; après un échec, aucune nouvelle requête avant un délai (``Retry-After``
du hub respecté pour un 429). Après un 401/403 (secret erroné ou révoqué), aucune nouvelle requête tant que le fichier de
secret n'a pas changé (mtime_ns, inode, taille) ou que ``AUTH_BACKOFF`` s ne se sont pas écoulées. Le secret n'est ni journalisé ni présent dans une exception."""
import asyncio
import json
import os
from time import monotonic

import httpx
from rpg_kit.secrets import PrivateFileError, read_private_file

SERVICE = "media"
AUDIENCE = "rpg-hub"
SCOPES = ["hub:membership"]
PATH = "/api/v1/auth/service-token"
MARGIN = 30.0
FAILURE_BACKOFF = 5.0
AUTH_BACKOFF = 300.0
MAX_BACKOFF = 900.0
MAX_RESPONSE_BYTES = 16384
SECRET_FILE_MAX_BYTES = 256


class ServiceTokenError(Exception):
    """Échec générique d'obtention du jeton ; ``reason`` : hub_unauthorized, hub_forbidden, hub_rate_limited,
    hub_unavailable ou invalid_response. Ne contient jamais le secret, le corps du hub ni l'exception d'origine."""

    def __init__(self, reason="hub_unavailable"):
        super().__init__("Hub service token unavailable (%s)" % reason)
        self.reason = reason


def read_hub_secret(path):
    """Secret ASCII imprimable de 32 à 128 caractères (bornes du hub) depuis un fichier privé ; sinon PrivateFileError."""
    raw = read_private_file(path, SECRET_FILE_MAX_BYTES)
    try:
        secret = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise PrivateFileError("invalid") from None
    if not 32 <= len(secret) <= 128 or any(not 0x21 <= ord(ch) <= 0x7E for ch in secret):
        raise PrivateFileError("invalid")
    return secret


class ServiceTokenProvider:
    def __init__(self, origin, secret_file, *, transport=None, clock=monotonic, audience=AUDIENCE, scopes=SCOPES):
        """`audience`, `scopes` : par défaut le hub (`hub:membership`) ; `rpg-codex`/`codex:read` pour lire la fiche de
        direction artistique (art_direction.py)."""
        self.origin, self.secret_file, self.transport, self.clock = origin, secret_file, transport, clock
        self.audience, self.scopes = audience, list(scopes)
        self._token, self._valid_until = None, 0.0
        self._blocked_until, self._blocked_error, self._blocked_sig = 0.0, None, None
        self._lock, self._loop = None, None

    def __repr__(self):
        return "ServiceTokenProvider(%r)" % self.origin

    def _guard(self):
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock

    async def __call__(self):
        async with self._guard():
            now = self.clock()
            if self._token is not None and now < self._valid_until:
                return self._token
            sig = self._file_signature()
            if now < self._blocked_until and (self._blocked_sig is None or sig == self._blocked_sig):
                # Nouvelle instance à chaque appel : pas de traceback qui grossit, pas de contexte conservé.
                raise ServiceTokenError(self._blocked_error.reason) from None
            try:
                self._token, ttl = await self._fetch()
            except ServiceTokenError as error:
                self._token = None
                self._block(error, getattr(error, "retry_after", None), sig)
                raise
            except PrivateFileError:
                # Fichier absent/illisible : pas de requête hub, relecture possible rapidement mais pas en boucle serrée.
                self._token = None
                raise
            self._valid_until = self.clock() + ttl
            self._blocked_until, self._blocked_sig = 0.0, None
            return self._token

    def _file_signature(self):
        """Signature du fichier de secret (jamais son contenu) ; None si absent/illisible."""
        try:
            st = os.stat(self.secret_file)
        except (OSError, TypeError, ValueError):
            return None
        return st.st_mtime_ns, st.st_ino, st.st_size

    def _block(self, error, retry_after, sig=None):
        auth = error.reason in ("hub_unauthorized", "hub_forbidden") and sig is not None
        if auth:
            delay = AUTH_BACKOFF
        else:
            delay = FAILURE_BACKOFF if retry_after is None else min(max(float(retry_after), FAILURE_BACKOFF), MAX_BACKOFF)
        self._blocked_until, self._blocked_error = self.clock() + delay, error
        self._blocked_sig = sig if auth else None

    async def _fetch(self):
        secret = read_hub_secret(self.secret_file)
        body = {"service": SERVICE, "secret": secret, "audience": self.audience, "scopes": self.scopes}
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False,
                                         transport=self.transport) as client:
                async with client.stream("POST", self.origin + PATH, json=body,
                                         headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as response:
                    status = response.status_code
                    if status != 200:
                        error = ServiceTokenError({401: "hub_unauthorized", 403: "hub_forbidden",
                                                   429: "hub_rate_limited"}.get(status, "hub_unavailable"))
                        if status == 429:
                            retry = response.headers.get("retry-after", "")
                            error.retry_after = int(retry) if retry.strip().isdigit() else MAX_BACKOFF
                        raise error
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_RESPONSE_BYTES:
                            raise ServiceTokenError("invalid_response")
        except ServiceTokenError:
            raise
        except Exception:
            raise ServiceTokenError("hub_unavailable") from None
        finally:
            del secret, body
        try:
            payload = json.loads(bytes(data))
            token, expires = payload["access_token"], payload["expires_in"]
            if (not isinstance(token, str) or not token or len(token) > 16384
                    or any(not 0x21 <= ord(ch) <= 0x7E for ch in token)
                    or type(expires) is not int or not 1 <= expires <= 300):
                raise ValueError()
        except Exception:
            raise ServiceTokenError("invalid_response") from None
        return token, (expires - MARGIN if expires > 2 * MARGIN else expires / 2)
