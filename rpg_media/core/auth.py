from __future__ import annotations

from time import monotonic

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from rpg_kit.identity import require_scope
from rpg_kit.jwks import JwksCache

from rpg_media.config import Settings
from rpg_media.core.observability import bind


class IdentityVerifier:
    """Media audience over the shared rpg-kit JWKS cache.

    rpg-kit enforces the identity-v1 contract: strict 300 s TTL (no stale keys while the source
    is down), refresh only for a well-formed token with an unknown ``kid``, at most one download
    per 30 s, JWKS file only in development, plain HTTP only to loopback in development."""

    def __init__(self, settings: Settings, *, transport=None, clock=monotonic):
        self.settings = settings
        if settings.jwks_file and not settings.development:
            raise ValueError("File JWKS requires development mode")
        try:
            self.cache = JwksCache(None if settings.jwks_file else settings.jwks_url, file=settings.jwks_file,
                                   development=settings.development, transport=transport, clock=clock)
        except ValueError:
            raise ValueError("Invalid JWKS URL") from None

    def verify(self, token: str) -> dict:
        claims = self.cache.verify(token, issuer=self.settings.issuer, audience="rpg-media")
        bind(user_id=claims.get("sub"))
        return claims


def authenticated_principal(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))) -> dict:
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, headers={"WWW-Authenticate":"Bearer"})
    try:
        principal = request.app.state.identity.verify(token)
    except Exception:
        raise HTTPException(401, headers={"WWW-Authenticate":"Bearer"}) from None
    return principal


def read_principal(principal: dict = Depends(authenticated_principal)) -> dict:
    try:
        require_scope(principal, "media:read")
    except PermissionError:
        raise HTTPException(403) from None
    return principal


TABLE_ROUTES = {"/api/v1/presentation-assets", "/api/v1/presentation-assets/{ident}/visibility",
                "/api/v1/jobs/{ident}/regenerate", "/api/v1/assets/{ident}/visibility", "/api/v1/speech/live",
                "/api/v1/transcriptions", "/api/v1/session-recordings", "/api/v1/session-recordings/{ident}/segments",
                "/api/v1/session-recordings/{ident}/close", "/api/v1/session-recordings/{ident}"}


def generate_principal(request: Request, principal: dict = Depends(authenticated_principal)) -> dict:
    # La table ne génère rien : elle importe et diffuse (présentation), relance une image ou une voix de campagne en
    # échec, révèle l'image d'un job dont le MJ a demandé la diffusion publique (Messages d'erreur guidés, lot 2) et
    # fait lire le MJ à voix haute sur la télé, phrase par phrase, sans job ni asset (voix en direct, lot 5 de la voix),
    # relaie la phrase dictée d'un joueur pour la transcrire (saisie vocale, lot 1) et l'enregistrement de la séance (lot 5).
    if principal.get("sub")=="service/table" and request.scope.get("route").path not in TABLE_ROUTES:
        raise HTTPException(403)
    try:
        require_scope(principal, "media:generate")
    except PermissionError:
        raise HTTPException(403) from None
    return principal
