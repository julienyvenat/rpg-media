from __future__ import annotations

import json
from threading import Lock
from time import monotonic
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx

from rpg_media.config import Settings
from .identity import InvalidIdentity, require_scope, verify_token


class IdentityVerifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.keys = None
        self.expires = 0.0
        self.last_fetch = float("-inf")
        self.lock = Lock()
        if settings.jwks_file and not settings.development:
            raise ValueError("File JWKS requires development mode")
        url = urlparse(settings.jwks_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError("Invalid JWKS URL")

    def fetch(self):
        if self.settings.jwks_file:
            with self.settings.jwks_file.open("rb") as file:
                content = file.read(65537)
        else:
            with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
                with client.stream("GET", self.settings.jwks_url) as response:
                    response.raise_for_status()
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > 65536:
                            raise InvalidIdentity("Invalid identity")
                    content = bytes(data)
        if len(content) > 65536:
            raise InvalidIdentity("Invalid identity")
        keys = json.loads(content)
        if not isinstance(keys, dict) or not isinstance(keys.get("keys"), list) or not 1 <= len(keys["keys"]) <= 8:
            raise InvalidIdentity("Invalid identity")
        self.keys, self.expires = keys, monotonic() + 300

    def verify(self, token: str) -> dict:
        with self.lock:
            if monotonic() >= self.expires:
                if monotonic() - self.last_fetch < 30:
                    raise InvalidIdentity("Invalid identity")
                self.last_fetch = monotonic()
                self.fetch()
            try:
                return verify_token(token, self.keys, issuer=self.settings.issuer,
                                    audience="rpg-media", development=self.settings.development)
            except InvalidIdentity:
                # One bounded refresh for rotation; cached state is never accepted beyond expiry.
                if monotonic() - self.last_fetch < 30:
                    raise
                self.last_fetch = monotonic()
                self.fetch()
                return verify_token(token, self.keys, issuer=self.settings.issuer,
                                    audience="rpg-media", development=self.settings.development)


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


def generate_principal(principal: dict = Depends(authenticated_principal)) -> dict:
    try:
        require_scope(principal, "media:generate")
    except PermissionError:
        raise HTTPException(403) from None
    return principal
