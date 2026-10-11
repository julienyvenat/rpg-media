from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import timezone
from time import perf_counter
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from rpg_media.mcp.server import create_mcp
from rpg_media.config import Settings
from rpg_media.core.auth import IdentityVerifier, read_principal
from rpg_media.core.observability import LOGGER, configure_logging
from rpg_media.core.storage import AssetStore


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or Settings.from_env()
    store = AssetStore(settings)
    mcp = create_mcp()
    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    allowed_hosts.extend(h.strip() for h in os.environ.get("MEDIA_ALLOWED_HOSTS", "").split(",") if h.strip())
    mcp_app = mcp.streamable_http_app(json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts,
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"]))

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            store.close()

    app = FastAPI(title="rpg-media", version="0.1.0", docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.state.mcp = mcp
    app.state.store = store
    app.state.identity = IdentityVerifier(settings)

    def error(request, status, headers=None):
        codes = {401:"unauthorized", 403:"forbidden", 404:"not_found", 422:"validation_error", 500:"internal_error"}
        return JSONResponse({"error":{"code":codes.get(status,"http_error"), "message":"Request failed", "details":[]},
                             "request_id":request.state.request_id}, status_code=status, headers=headers)

    @app.middleware("http")
    async def request_log(request, call_next):
        try:
            request_id = str(UUID(request.headers.get("X-Request-ID", "")))
        except ValueError:
            request_id = str(uuid4())
        request.state.request_id = request_id
        start = perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            response = error(request, 500)
        response.headers["X-Request-ID"] = request_id
        LOGGER.info("HTTP request completed", extra={"event":"http_request", "request_id":request_id,
                    "method":request.method, "route":getattr(request.scope.get("route"),"path","unmatched"),
                    "status":response.status_code, "duration_ms":round((perf_counter()-start)*1000,3)})
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error(request, exc.status_code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(request, 422)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "service": "rpg-media"}

    def asset_for(ident, principal):
        asset = store.get(ident, principal)
        if asset is None:
            raise HTTPException(404)
        return asset

    @app.get("/api/v1/assets/{ident}")
    def asset_metadata(ident: UUID, principal: dict = Depends(read_principal)):
        asset = asset_for(str(ident), principal)
        data = asset.model_dump(exclude={"prompt", "owner_sub"})
        data["created_at"] = asset.created_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        data["cost_amount"] = str(asset.cost_amount)
        data["url"] = f"/api/v1/assets/{ident}/file"
        return data

    @app.get("/api/v1/assets/{ident}/file")
    def asset_file(ident: UUID, request: Request, principal: dict = Depends(read_principal)):
        asset = asset_for(str(ident), principal)
        path = store.blob_path(asset)
        if not path.is_file():
            raise HTTPException(404)
        etag = '"'+asset.content_sha256+'"'
        headers = {"ETag":etag, "Cache-Control":"private, max-age=3600", "Vary":"Authorization",
                   "X-Content-Type-Options":"nosniff"}
        candidates = request.headers.get("If-None-Match", "").split(",")
        if any(value.strip().removeprefix("W/") in (etag,"*") for value in candidates):
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type=asset.mime, headers=headers)

    app.router.routes.append(Route("/mcp", endpoint=mcp_app, methods=["GET", "POST", "DELETE"]))
    return app
